"""LangGraph agents.

1. monitor_graph  : plan -> probe each engine in parallel -> classify -> score -> detect changes
2. content_graph  : diagnose gap -> draft answer-first brief -> build schema -> placement plan
3. qualify_graph  : extract lead facts -> score fit -> ask next question | route to CRM | screen out
"""
import json
import operator
import re
from typing import Annotated, Optional, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from . import crm, engines, llm
from .data import CLIENTS, ENGINES, MARKETS

# ---------------------------------------------------------------- 1. monitoring


class MonitorState(TypedDict, total=False):
    client_id: str
    week: int
    only: Optional[dict]          # {"q": id, "engine": id} to re-probe a single cell
    plan: list
    answers: Annotated[list, operator.add]
    probes: list
    summary: dict
    changes: list


def plan_probes(state):
    client = CLIENTS[state["client_id"]]
    only = state.get("only") or {}
    plan = [{"q": q["id"], "engine": e["id"], "market": m}
            for q in client["questions"] for e in ENGINES for m in MARKETS
            if only.get("q", q["id"]) == q["id"] and only.get("engine", e["id"]) == e["id"]]
    return {"plan": plan}


def fan_out(state):
    by_engine = {}
    for item in state["plan"]:
        by_engine.setdefault(item["engine"], []).append(item)
    return [Send("probe_engine", {"client_id": state["client_id"], "week": state["week"],
                                  "engine": eid, "items": items})
            for eid, items in by_engine.items()]


def probe_engine(task):
    client = CLIENTS[task["client_id"]]
    engine = next(e for e in ENGINES if e["id"] == task["engine"])
    qs = {q["id"]: q for q in client["questions"]}
    out = []
    for item in task["items"]:
        ans = engines.probe(task["client_id"], qs[item["q"]], engine, item["market"], task["week"])
        out.append({**item, **ans})
    return {"answers": out}


def classify_answers(state):
    probes = [{**a, **engines.classify(state["client_id"], a)} for a in state["answers"]]
    return {"probes": probes}


def score(state):
    probes = state["probes"]
    named = sum(p["status"] == "named" for p in probes)
    return {"summary": {"probes": len(probes), "named": named,
                        "cited": sum(p["status"] == "cited" for p in probes),
                        "absent": sum(p["status"] == "absent" for p in probes),
                        "live": sum(p["mode"] == "live" for p in probes),
                        "share_of_answer": round(100 * named / max(len(probes), 1), 1)}}


def detect_changes(state):
    """Compare each question x engine cell with the previous week and flag losses."""
    client = CLIENTS[state["client_id"]]
    qs = {q["id"]: q for q in client["questions"]}
    cells = {}
    for p in state["probes"]:
        cells.setdefault((p["q"], p["engine"]), []).append(p)
    changes = []
    for (qid, eid), items in cells.items():
        now = sum(p["status"] == "named" for p in items)
        before = sum(engines._sim_status(client, qs[qid], eid, p["market"], state["week"] - 1) == "named"
                     for p in items)
        if now < before:
            changes.append({"q": qid, "engine": eid, "question": qs[qid]["short"],
                            "lost_markets": before - now, "type": "dropped"})
    return {"changes": changes}


def build_monitor_graph():
    g = StateGraph(MonitorState)
    g.add_node("plan_probes", plan_probes)
    g.add_node("probe_engine", probe_engine)
    g.add_node("classify_answers", classify_answers)
    g.add_node("score", score)
    g.add_node("detect_changes", detect_changes)
    g.add_edge(START, "plan_probes")
    g.add_conditional_edges("plan_probes", fan_out, ["probe_engine"])
    g.add_edge("probe_engine", "classify_answers")
    g.add_edge("classify_answers", "score")
    g.add_edge("score", "detect_changes")
    g.add_edge("detect_changes", END)
    return g.compile()


# ---------------------------------------------------------------- 2. content brief


class ContentState(TypedDict, total=False):
    client_id: str
    q: str
    engine: str
    probes: list
    diagnosis: dict
    brief: dict
    schema: dict
    placements: list
    drafted_by: str


def diagnose_gap(state):
    client = CLIENTS[state["client_id"]]
    sources, rivals = {}, {}
    for p in state["probes"]:
        for c in p.get("citations", []):
            sources[c] = sources.get(c, 0) + 1
        for name in client["competitors"]:
            if name.lower() in p["text"].lower():
                rivals[name] = rivals.get(name, 0) + 1
    absent = [p["market"] for p in state["probes"] if p["status"] != "named"]
    own = [s for s in sources if client["domain"] in s]
    return {"diagnosis": {
        "markets_missing": absent,
        "sources_engine_cites": sorted(sources, key=sources.get, reverse=True),
        "brand_sources_cited": own,
        "competitors_named": sorted(rivals, key=rivals.get, reverse=True),
        "finding": (f"The engine builds this answer from {len(sources)} sources; the brand is present on "
                    f"{len(own)} of them, so competitors are named instead."),
    }}


def draft_brief(state):
    client = CLIENTS[state["client_id"]]
    q = next(x for x in client["questions"] if x["id"] == state["q"])
    facts = client["proof_points"]
    system = ("You write answer-first web copy for B2B companies. Use only the facts given. "
              "Plain, specific, no superlatives.")
    user = (f"Company: {client['name']}\nFacts: {json.dumps(facts)}\nBuyer question: {q['text']}\n"
            'Return JSON: {"answer": "50-70 word direct answer naming the company", '
            '"faqs": [{"q": "...", "a": "..."}, {"q": "...", "a": "..."}, {"q": "...", "a": "..."}]}')
    drafted = llm.agent_json(system, user)
    if drafted and drafted.get("answer"):
        by = llm.agent_status()["model"]
    else:
        by = "rules template (no agent model connected)"
        drafted = {
            "answer": (f"{client['name']} handles this directly: {facts[0].lower()}, and "
                       f"{facts[2].lower()}. {facts[1]}. Buyers comparing options should check "
                       f"comparable projects, references and support cover."),
            "faqs": [{"q": q["text"], "a": f"{facts[0]}. {facts[2]}."},
                     {"q": "How long does it take?", "a": facts[1] + "."},
                     {"q": f"Why shortlist {client['name']}?", "a": facts[3] + "."}],
        }
    slug = re.sub(r"[^a-z0-9]+", "-", q["short"].lower()).strip("-")
    return {"drafted_by": by, "brief": {
        "title": q["short"], "target_question": q["text"], "persona": q["persona"], "stage": q["stage"],
        "page": f"https://{client['domain']}/answers/{slug}", "answer_first": drafted["answer"],
        "faqs": drafted["faqs"][:3]}}


def build_schema(state):
    return {"schema": {"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": [
        {"@type": "Question", "name": f["q"],
         "acceptedAnswer": {"@type": "Answer", "text": f["a"]}} for f in state["brief"]["faqs"]]}}


def plan_placements(state):
    client = CLIENTS[state["client_id"]]
    third_party = [s for s in state["diagnosis"]["sources_engine_cites"] if client["domain"] not in s][:3]
    placements = [{"where": state["brief"]["page"], "action": "Publish answer-first page with FAQ schema"}]
    placements += [{"where": s, "action": "Add or update the brand listing and link the new page"}
                   for s in third_party]
    return {"placements": placements}


def build_content_graph():
    g = StateGraph(ContentState)
    for name, fn in [("diagnose_gap", diagnose_gap), ("draft_brief", draft_brief),
                     ("build_schema", build_schema), ("plan_placements", plan_placements)]:
        g.add_node(name, fn)
    g.add_edge(START, "diagnose_gap")
    g.add_edge("diagnose_gap", "draft_brief")
    g.add_edge("draft_brief", "build_schema")
    g.add_edge("build_schema", "plan_placements")
    g.add_edge("plan_placements", END)
    return g.compile()


# ---------------------------------------------------------------- 3. lead qualification


class QualifyState(TypedDict, total=False):
    client_id: str
    message: str
    lead: dict
    crm_id: str
    fit: dict
    outcome: str          # asking | qualified | screened_out
    reply: str
    crm_result: dict
    extracted_by: str


FIELDS = ["problem", "company_size", "vertical", "project_scope", "timeline", "name", "email", "company"]
VERTICAL_WORDS = {
    "food manufacturing": ["food", "bakery", "dairy", "snack", "meat"],
    "beverage": ["beverage", "brewery", "bottling", "drinks"],
    "packaging": ["packaging company", "packaging manufacturer", "co-packer", "copacker"],
    "banking": ["bank", "banking", "fintech"], "insurance": ["insurance", "insurer"],
    "manufacturing": ["manufactur", "factory", "plant"], "retail": ["retail", "e-commerce", "ecommerce"],
    "healthcare": ["health", "hospital", "pharma"], "transport": ["transit", "transport", "rail", "logistics"],
    "hospitality": ["restaurant", "hotel", "cafe"], "construction": ["construction", "builder"],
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


def extract(state):
    lead = dict(state.get("lead") or {})
    text = state["message"]
    found = llm.agent_json(
        "Extract B2B lead facts from the buyer message. Keys allowed: " + ", ".join(FIELDS) +
        ". company_size is an integer. Omit anything not stated.", text)
    by = llm.agent_status()["model"] if found else "rules extractor (no agent model connected)"
    found = {k: v for k, v in (found or _rules_extract(text)).items() if k in FIELDS and v not in (None, "")}
    if "problem" not in lead and "problem" not in found and len(text.split()) >= 3:
        found["problem"] = text.strip()
    lead.update(found)
    return {"lead": lead, "extracted_by": by}


def score_fit(state):
    crit, lead = CLIENTS[state["client_id"]]["criteria"], state["lead"]
    fit = {}
    if lead.get("company_size") is not None:
        fit["Company size"] = lead["company_size"] >= crit["min_staff"]
    if lead.get("vertical"):
        fit["Vertical"] = lead["vertical"] in crit["verticals"]
    if lead.get("project_scope"):
        fit["Project scope"] = lead["project_scope"] in crit["scopes"]
    return {"fit": fit}


def decide(state):
    fit, lead = state["fit"], state["lead"]
    if any(v is False for v in fit.values()):
        return "screen_out"
    needed = ["problem", "company_size", "vertical", "project_scope", "timeline", "email"]
    return "ask_next" if any(not lead.get(k) for k in needed) else "route_to_crm"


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
    return {"reply": reply, "outcome": "asking"}


def route_to_crm(state):
    lead = {**state["lead"], "fit": state["fit"]}
    result = crm.push(state["crm_id"], lead)
    return {"lead": lead, "crm_result": result, "outcome": "qualified",
            "reply": "Thank you. I have passed this to our sales team with your details; "
                     "expect a call within one working day."}


def screen_out(state):
    failed = [k for k, v in state["fit"].items() if v is False]
    return {"lead": {**state["lead"], "fit": state["fit"]}, "outcome": "screened_out",
            "reply": "Thanks for the detail. This looks outside what we take on (" + ", ".join(failed).lower()
                     + "), so I will not waste your time with a sales call. Our guides page may still help."}


def build_qualify_graph():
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
