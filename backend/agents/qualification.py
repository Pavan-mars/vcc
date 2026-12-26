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


FIELDS = ["problem", "company_size", "vertical", "project_scope", "timeline", "name", "email", "company"]
VERTICAL_WORDS = {
    "food manufacturing": ["food", "bakery", "dairy", "snack", "meat"],
    "beverage": ["beverage", "brewery", "bottling", "drinks"],
    "packaging": ["packaging company", "packaging manufacturer", "co-packer", "copacker"],
    "banking": ["bank", "banking", "fintech"], "insurance": ["insurance", "insurer"],
    "manufacturing": ["manufactur", "factory", "plant"], "retail": ["retail", "e-commerce", "ecommerce"],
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
        found = _clean(_rules_extract(text))
    if "problem" not in lead and "problem" not in found and len(text.split()) >= 3:
        found["problem"] = text.strip()
    lead.update(found)
    return {"lead": lead, "extracted_by": by}


def score_fit(state):
    crit, lead = CLIENTS[state["client_id"]]["criteria"], state["lead"]
    fit = {}
    if lead.get("company_size") is not None:
        fit["Company size"] = lead["company_size"] >= crit["min_staff"]
    # An empty list means the client set no filter on that criterion.
    if lead.get("vertical") and crit["verticals"]:
        fit["Vertical"] = lead["vertical"] in crit["verticals"]
    if lead.get("project_scope") and crit["scopes"]:
        fit["Project scope"] = lead["project_scope"] in crit["scopes"]
    return {"fit": fit}


def decide(state):
    fit, lead = state["fit"], state["lead"]
    if any(v is False for v in fit.values()):
        return "screen_out"
    needed = ["problem", "company_size", "vertical", "project_scope", "timeline", "email", "name", "company"]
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
    if not lead.get("problem"):
        reply = "What are you trying to fix?"
    elif not lead.get("project_scope"):
        reply = "Understood. What kind of project is this: a retrofit, a new build, an upgrade or something else?"
    elif not lead.get("company_size") or not lead.get("vertical"):
        reply = "Thanks. Roughly how many staff do you have, and which industry are you in?"
    elif not lead.get("timeline"):
        reply = "And when do you need this live?"
    else:
        reply = "That sounds like a fit. Who should our team contact? A name, company and work email is enough."
    # With a model connected the agent answers what the buyer asked, then asks the same next question.
    client = CLIENTS[state["client_id"]]
    written = llm.agent_chat(
        f"You are the assistant on the website of {client['name']}. Reply to the buyer in at most two short "
        "sentences. If they asked something, answer it using only these facts: "
        + "; ".join(client.get("proof_points") or ["no further facts"]) + ". Never state prices, dates or "
        "commitments that are not in those facts. Then ask exactly this, in your own words: " + reply,
        state["message"], task="converse", timeout=30)
    if written and written.strip() and _grounded(written, client, state["message"], reply):
        return {"reply": written.strip()[:700], "outcome": "asking", "replied_by": llm.model_for("converse")}
    return {"reply": reply, "outcome": "asking",
            "replied_by": "rules (model reply rejected: unsupported claim)" if written else "rules"}


def route_to_crm(state):
    lead = {**state["lead"], "fit": state["fit"]}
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
    return {"lead": {**state["lead"], "fit": state["fit"]}, "outcome": "screened_out",
            "reply": "Thanks for the detail. This looks outside what we take on (" + ", ".join(failed).lower()
                     + "), so I will not waste your time with a sales call. Our guides page may still help."}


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
