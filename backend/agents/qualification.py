"""Qualification graph: extract lead facts -> score fit -> ask next | route to CRM | screen out."""
import re
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from ..config import CLIENTS
from ..connectors import crm
from ..models import gateway as llm


class QualifyState(TypedDict, total=False):
    client_id: str
    message: str
    lead: dict
    crm_id: str
    push_key: str         # identifies this conversation's CRM push, so it is sent once
    fit: dict
    outcome: str          # asking | qualified | screened_out | delivery_failed
    reply: str
    crm_result: dict
    extracted_by: str
    replied_by: str


FIELDS = ["problem", "company_size", "vertical", "project_scope", "timeline", "name", "email", "company", "region"]
REGION_WORDS = {
    "United States": ["united states", "usa", "u.s.", "america", "texas", "california", "ohio", "new york"],
    "Canada": ["canada", "ontario", "quebec", "alberta", "toronto"],
    "Europe": ["europe", "germany", "france", "netherlands", "spain", "italy", "poland", "ireland",
               "united kingdom", "england", "scotland"],
    "India": ["india", "bengaluru", "bangalore", "mumbai", "chennai", "hyderabad", "pune", "delhi"],
}
# What a visitor's referrer or a buyer's own words can say about where they found the client.
AI_ENGINES = {"ChatGPT": ["chatgpt", "chat gpt", "openai"], "Perplexity": ["perplexity"], "Gemini": ["gemini"],
              "Copilot": ["copilot"], "Claude": ["claude"], "Google AI Overviews": ["ai overview", "google ai"]}
AI_HOSTS = {"chatgpt.com": "ChatGPT", "chat.openai.com": "ChatGPT", "perplexity.ai": "Perplexity",
            "gemini.google.com": "Gemini", "copilot.microsoft.com": "Copilot", "claude.ai": "Claude"}
ROUTE_FIELDS = ("region", "vertical", "project_scope")
UNKNOWN_REGION = "Not recognised"


def engine_from_host(value):
    """The AI engine a referrer address points at, if any."""
    host = re.sub(r"^[a-z]+://", "", str(value or "").strip().lower()).split("/")[0].split("?")[0]
    host = host[4:] if host.startswith("www.") else host
    return next((name for h, name in AI_HOSTS.items() if host == h or host.endswith("." + h)), None)


AI_SOURCE_LABELS = {"chatgpt": "ChatGPT", "openai": "ChatGPT", "perplexity": "Perplexity", "gemini": "Gemini",
                    "copilot": "Copilot", "claude": "Claude"}


def engine_from_source(value):
    """The AI engine a utm_source value names: an engine's host, or the short label engines and
    marketers use for it (chatgpt, perplexity). The whole value must match, not part of it."""
    label = str(value or "").strip().lower()
    return engine_from_host(label) or AI_SOURCE_LABELS.get(label)


_FOUND = r"(?:found|heard|came|come|saw|seen|discovered|learned|learnt|got)"
_SAID = r"(?:recommended|recommends|suggested|suggests|mentioned|mentions|told|pointed|listed|named|sent|led|referred|said|brought)"
_ASKED = r"(?:asked|asking|searched|searching|queried|prompted)"
_GAP = r"(?:[^\w.!?]+\w+){0,6}?[^\w.!?]+"   # a few words, inside one sentence


def self_reported(text):
    """The engine a buyer says they found the client through. The words must tie the finding to
    the engine ("found you through ChatGPT", "Perplexity suggested you", "asked Gemini"): an engine
    named elsewhere in a message that also has a finding verb is not a referral."""
    low = " " + text.lower() + " "
    for name, words in AI_ENGINES.items():
        engine = "(?:" + "|".join(re.escape(w).replace(r"\ ", r"\s+") for w in words) + r")\b"
        patterns = (
            rf"\b{_FOUND}\b{_GAP}(?:via|through|from|on|in|using|by\s+asking)\s+(?:the\s+|an?\s+)?{engine}",
            rf"\b{engine}(?:[^\w.!?]+\w+){{0,2}}?[^\w.!?]+{_SAID}\b",
            rf"\b{_SAID}\b{_GAP}by\s+{engine}",
            rf"\b{_ASKED}\s+(?:on\s+|in\s+|with\s+)?{engine}",
            rf"\b(?:via|through)\s+{engine}",
        )
        if any(re.search(p, low) for p in patterns):
            return name
    return None


def needs_region(client):
    """True when the client's fit rules or routing depend on where the buyer is."""
    return bool((client["criteria"].get("regions") or [])
                or any(r["field"] == "region" for r in (client.get("routing") or {}).get("rules") or []))


def assign(client, lead):
    """The sales team a lead goes to: the first routing rule that matches, else the default team."""
    routing = client.get("routing") or {}
    for rule in routing.get("rules") or []:
        if str(lead.get(rule["field"]) or "").lower() == rule["value"].lower():
            return rule["team"], f"{rule['field'].replace('_', ' ')} is {rule['value']}"
    return routing.get("default") or "Sales team", "default team (no routing rule matched)"
VERTICAL_WORDS = {
    "food manufacturing": ["food", "bakery", "dairy", "snack", "meat"],
    "beverage": ["beverage", "brewery", "bottling", "drinks"],
    "packaging": ["packaging company", "packaging manufacturer", "co-packer", "copacker"],
    "banking": ["bank", "banking", "fintech"], "insurance": ["insurance", "insurer"],
    "manufacturing": ["manufactur", "factory"], "retail": ["retail", "e-commerce", "ecommerce"],
    "healthcare": ["health", "hospital", "pharma"], "transport": ["transit", "transport", "rail", "logistics"],
    "hospitality": ["restaurant", "hotel", "cafe", "hospitality"], "construction": ["construction", "builder"],
}
SCOPE_WORDS = {
    "line retrofit": ["retrofit"], "new line": ["new line", "greenfield"],
    "controls upgrade": ["controls upgrade", "plc upgrade", "scada"],
    "agentic ai": ["agent", "agentic", "langgraph"], "sdlc transformation": ["sdlc", "software delivery"],
    "data platform": ["data platform", "lakehouse", "databricks"], "mlops": ["mlops", "model deployment"],
}


def _rules_extract(text):
    found, low = {}, text.lower()
    m = re.search(r"(\d[\d,]*)\s*\+?\s*(?:staff|employees|people|person|headcount)", low)
    if m:
        found["company_size"] = int(m.group(1).replace(",", ""))
    for label, words in VERTICAL_WORDS.items():
        if any(w in low for w in words):
            found["vertical"] = label
            break
    for label, words in SCOPE_WORDS.items():
        if any(w in low for w in words):
            found["project_scope"] = label
            break
    for label, words in REGION_WORDS.items():
        if any(re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", low) for w in words):
            found["region"] = label
            break
    m = re.search(r"\b(?:by|before|in|within)\s+(q[1-4](?:\s+\d{4})?|\d+\s+(?:weeks?|months?)|"
                  r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*(?:\s+\d{4})?|next\s+\w+)", low)
    if m:
        found["timeline"] = m.group(1).upper() if m.group(1).startswith("q") else m.group(1)
    m = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", text)
    if m:
        found["email"] = m.group(0)
    m = re.search(r"(?i:i am|i'm|my name is|this is)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)", text)
    if m:
        found["name"] = m.group(1)
    m = re.search(r"(?:\bat|\bfrom|\bwith)\s+([A-Z][\w&]+(?:\s+[A-Z][\w&]+){0,2})", text)
    if m:
        found["company"] = m.group(1)
    return found


def _clean(found):
    """Keep only known fields of the expected type, so odd model output cannot break scoring."""
    out = {}
    for k, v in (found.items() if isinstance(found, dict) else []):
        if k not in FIELDS or v in (None, ""):
            continue
        if k == "company_size":
            try:
                v = int(str(v).replace(",", "").strip())
            except ValueError:
                continue
        elif not isinstance(v, str) or not v.strip():
            continue
        else:
            v = v.strip()[:300]
            if k in ("vertical", "project_scope"):
                v = v.lower()
            if k == "region" and v not in REGION_WORDS:   # routing rules match on the known regions
                v = _rules_extract(v).get("region")
                if not v:
                    continue
        out[k] = v
    return out


def extract(state):
    lead = dict(state.get("lead") or {})
    text = state["message"]
    found = llm.agent_json(
        "Extract B2B lead facts from the buyer message. Keys allowed: " + ", ".join(FIELDS) +
        ". company_size is an integer. Omit anything not stated.", text, task="extract")
    found = _clean(found)
    if found:
        by = llm.model_for("extract")
    else:
        by = f"rules extractor ({llm.fallback_reason('extract')})"
        # Keyword rules read every message, so a later one must not overwrite what the buyer
        # already said: a company called Harbor Foods does not change a brewery's industry.
        found = {k: v for k, v in _clean(_rules_extract(text)).items()
                 if k not in ("vertical", "project_scope", "region") or not lead.get(k)}
    if "problem" not in lead and "problem" not in found and len(text.split()) >= 3:
        found["problem"] = text.strip()
    if "region" not in found and not lead.get("region"):   # the model may leave out what the rules can read
        found.update({k: v for k, v in _rules_extract(text).items() if k == "region"})
    if lead.get("region_asked") and not lead.get("region") and "region" not in found:
        # The buyer was asked and the answer is not a region the agent knows. It is recorded as
        # unrecognised and the conversation moves on: a reply the agent could not read must never
        # screen a buyer out or hold them in a loop.
        found["region"] = UNKNOWN_REGION
    lead.update(found)
    # Where the buyer found the client. A referrer seen by the page outranks what the buyer says;
    # with neither, the lead is a website chat and is not presented as an AI referral.
    seen = lead.get("attribution") or {}
    said = self_reported(text)
    if said and seen.get("basis") in (None, "none"):
        lead["attribution"] = {"basis": "self-reported", "engine": said, "confidence": "medium",
                               "evidence": "the buyer said so in the chat"}
        lead["source"], lead["engine"] = "AI search referral (self-reported)", said
        lead["trail"] = list(lead.get("trail") or []) + [f"Buyer said they found the client through {said}"]
    return {"lead": lead, "extracted_by": by}


def _is_competitor(client, lead):
    """True when the buyer's company or email domain is one of the client's listed competitors."""
    company = re.sub(r"[^a-z0-9]", "", str(lead.get("company") or "").lower())
    domain = re.sub(r"[^a-z0-9]", "", str(lead.get("email") or "").lower().split("@")[-1].rsplit(".", 1)[0])
    for name in client.get("competitors") or []:
        key = re.sub(r"[^a-z0-9]", "", name.lower())
        if key and (key in (company, domain) or (len(key) >= 6 and (key in company or key in domain))):
            return name
    return None


def score_fit(state):
    """Fit against the client's criteria, each with the value seen and what was required, plus the
    hard disqualifiers. A disqualifier ends the conversation whatever the fit says."""
    client, lead = CLIENTS[state["client_id"]], state["lead"]
    crit = client["criteria"]
    fit, why = {}, []

    def check(name, value, required, passed):
        fit[name] = passed
        why.append({"criterion": name, "value": value, "required": required, "passed": passed})
    if lead.get("company_size") is not None:
        check("Company size", f"{lead['company_size']} staff", f"at least {crit['min_staff']}",
              lead["company_size"] >= crit["min_staff"])
    # An empty list means the client set no filter on that criterion.
    if lead.get("vertical") and crit["verticals"]:
        check("Vertical", lead["vertical"], "one of: " + ", ".join(crit["verticals"]), lead["vertical"] in crit["verticals"])
    if lead.get("project_scope") and crit["scopes"]:
        check("Project scope", lead["project_scope"], "one of: " + ", ".join(crit["scopes"]),
              lead["project_scope"] in crit["scopes"])
    out = []
    rival = _is_competitor(client, lead)
    if rival:
        out.append(f"Works for a listed competitor ({rival})")
    regions = crit.get("regions") or []
    # Only a region the agent recognised can disqualify; an unrecognised answer goes to sales.
    if regions and lead.get("region") in REGION_WORDS and lead["region"] not in regions:
        out.append(f"Outside the regions served ({lead['region']})")
    if regions and lead.get("region") == UNKNOWN_REGION:
        why.append({"criterion": "Region", "value": "not recognised from the buyer's answer",
                    "required": "one of: " + ", ".join(regions), "passed": None})
    return {"fit": fit, "lead": {**lead, "rationale": why, "disqualifiers": out}}


def decide(state):
    fit, lead = state["fit"], state["lead"]
    if lead.get("disqualifiers") or any(v is False for v in fit.values()):
        return "screen_out"
    needed = ["problem", "company_size", "vertical", "project_scope", "timeline", "email", "name", "company"]
    if needs_region(CLIENTS[state["client_id"]]):
        needed.append("region")
    return "ask_next" if any(not lead.get(k) for k in needed) else "route_to_crm"


def _grounded(written, client, message, question):
    """Reject a model reply that states a figure, price or percentage found nowhere in the client's
    proof points, the buyer's own message or the scripted question, or that asks nothing."""
    allowed = " ".join(client.get("proof_points") or []) + " " + message + " " + question
    known = set(re.findall(r"\d[\d,.]*", allowed))
    stated = re.findall(r"\d[\d,.]*", written)
    return "?" in written and all(n in known for n in stated) and not re.search(r"[$£€]|guarantee", written, re.I)


def ask_next(state):
    lead = state["lead"]
    # Asked once, after the project is understood, when the client's fit rules or routing need it.
    asks_region = (needs_region(CLIENTS[state["client_id"]]) and not lead.get("region")
                   and all(lead.get(k) for k in ("problem", "project_scope", "company_size", "vertical", "timeline")))
    if asks_region:
        lead = {**lead, "region_asked": True}
    if not lead.get("problem"):
        reply = "What are you trying to fix?"
    elif not lead.get("project_scope"):
        reply = "Understood. What kind of project is this: a retrofit, a new build, an upgrade or something else?"
    elif not lead.get("company_size") or not lead.get("vertical"):
        reply = "Thanks. Roughly how many staff do you have, and which industry are you in?"
    elif not lead.get("timeline"):
        reply = "And when do you need this live?"
    elif asks_region:
        reply = "Which country or region is the site in?"
    else:
        reply = "That sounds like a fit. Who should our team contact? A name, company and work email is enough."
        if (lead.get("attribution") or {}).get("basis") == "none":
            reply += " And how did you find us?"
    # With a model connected the agent answers what the buyer asked, then asks the same next question.
    client = CLIENTS[state["client_id"]]
    written = llm.agent_chat(
        f"You are the assistant on the website of {client['name']}. Reply to the buyer in at most two short "
        "sentences. If they asked something, answer it using only these facts: "
        + "; ".join(client.get("proof_points") or ["no further facts"]) + ". Never state prices, dates or "
        "commitments that are not in those facts. Then ask exactly this, in your own words: " + reply,
        state["message"], task="converse", timeout=30)
    if written and written.strip() and _grounded(written, client, state["message"], reply):
        return {"reply": written.strip()[:700], "outcome": "asking", "lead": lead, "replied_by": llm.model_for("converse")}
    return {"reply": reply, "outcome": "asking", "lead": lead,
            "replied_by": "rules (model reply rejected: unsupported claim)" if written else "rules"}


DEFAULT_WEIGHTS = {"fit": 30, "need": 25, "urgency": 15, "contact": 10}


def priority(client, lead, fit):
    """A priority score for the sales inbox, out of 100, with what each part earned. It orders
    qualified leads; it does not qualify them (the fit filters and disqualifiers do that). The
    weights are an illustration until they are calibrated against what sales accepts and wins.
    Decision authority and budget are not asked in this build, so they are not scored."""
    w = {**DEFAULT_WEIGHTS, **(client.get("scoring") or {})}
    checks = list(fit.values())
    parts = [("Fit with the client's criteria", w["fit"], sum(bool(v) for v in checks) / len(checks) if checks else 0,
              f"{sum(bool(v) for v in checks)} of {len(checks)} criteria passed"),
             ("Need stated", w["need"], (0.6 if lead.get("project_scope") else 0) + (0.4 if len(lead.get("problem") or "") >= 20 else 0),
              (lead.get("project_scope") or "no project scope") + ("; problem described" if len(lead.get("problem") or "") >= 20 else "")),
             ("Timing given", w["urgency"], 1 if lead.get("timeline") else 0, lead.get("timeline") or "no timeline"),
             ("Contact details complete", w["contact"], sum(bool(lead.get(k)) for k in ("name", "email", "company")) / 3,
              f"{sum(bool(lead.get(k)) for k in ('name', 'email', 'company'))} of 3 given")]
    total = sum(weight for _, weight, _, _ in parts) or 1
    return {"score": round(100 * sum(weight * share for _, weight, share, _ in parts) / total),
            "parts": [{"name": n, "weight": weight, "earned": round(weight * share, 1), "why": why} for n, weight, share, why in parts],
            "note": "Illustrative weights. Decision authority and budget are not asked, so they are not scored."}


def route_to_crm(state):
    team, reason = assign(CLIENTS[state["client_id"]], state["lead"])
    lead = {**state["lead"], "fit": state["fit"], "assigned_team": team, "routing_reason": reason,
            "priority": priority(CLIENTS[state["client_id"]], state["lead"], state["fit"])}
    result = crm.push(state["crm_id"], lead, idem=state.get("push_key"))
    if result["mode"] == "failed":
        # The CRM did not accept the lead: do not tell the buyer it reached sales, and leave the
        # conversation open so the next message retries the push.
        return {"lead": lead, "crm_result": result, "outcome": "delivery_failed",
                "reply": "Thank you. I could not pass this to our sales team just now. "
                         "Send any message and I will try again."}
    return {"lead": lead, "crm_result": result, "outcome": "qualified",
            "reply": "Thank you. I have passed this to our sales team with your details; "
                     "expect a call within one working day."}


def screen_out(state):
    failed = [k for k, v in state["fit"].items() if v is False]
    # A disqualifier is recorded for the sales team but not spelled out to the buyer.
    detail = " (" + ", ".join(failed).lower() + ")" if failed else ""
    return {"lead": {**state["lead"], "fit": state["fit"]}, "outcome": "screened_out",
            "reply": "Thanks for the detail. This looks outside what we take on" + detail
                     + ", so I will not waste your time with a sales call. Our guides page may still help."}


def build_graph():
    g = StateGraph(QualifyState)
    for name, fn in [("extract", extract), ("score_fit", score_fit), ("ask_next", ask_next),
                     ("route_to_crm", route_to_crm), ("screen_out", screen_out)]:
        g.add_node(name, fn)
    g.add_edge(START, "extract")
    g.add_edge("extract", "score_fit")
    g.add_conditional_edges("score_fit", decide, ["ask_next", "route_to_crm", "screen_out"])
    for end in ("ask_next", "route_to_crm", "screen_out"):
        g.add_edge(end, END)
    return g.compile()
