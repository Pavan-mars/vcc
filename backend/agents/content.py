"""Content graph: diagnose gap -> draft answer-first brief -> build schema -> plan placements."""
import json
import re
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from ..config import CLIENTS
from ..models import gateway as llm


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
    absent = list(dict.fromkeys(p["market"] for p in state["probes"] if p["status"] != "named"))
    own = [s for s in sources if client["domain"] in s]
    return {"diagnosis": {
        "markets_missing": absent,
        "sources_engine_cites": sorted(sources, key=sources.get, reverse=True),
        "brand_sources_cited": own,
        "competitors_named": sorted(rivals, key=rivals.get, reverse=True),
        "finding": (f"The engine builds this answer from {len(sources)} sources; the brand is present on "
                    f"{len(own)} of them, so competitors are named instead."),
    }}


def _valid_draft(d):
    """A model draft is used only when it has the expected shape; otherwise the rules template runs."""
    if not isinstance(d, dict) or not isinstance(d.get("answer"), str) or not d["answer"].strip():
        return None
    raw = d.get("faqs") if isinstance(d.get("faqs"), list) else []
    faqs = [{"q": f["q"].strip(), "a": f["a"].strip()} for f in raw
            if isinstance(f, dict) and isinstance(f.get("q"), str) and isinstance(f.get("a"), str)
            and f["q"].strip() and f["a"].strip()]
    return {"answer": d["answer"].strip(), "faqs": faqs} if faqs else None


def draft_brief(state):
    client = CLIENTS[state["client_id"]]
    q = next(x for x in client["questions"] if x["id"] == state["q"])
    facts = client["proof_points"]
    system = ("You write answer-first web copy for B2B companies. Use only the facts given. "
              "Plain, specific, no superlatives.")
    user = (f"Company: {client['name']}\nFacts: {json.dumps(facts)}\nBuyer question: {q['text']}\n"
            'Return JSON: {"answer": "50-70 word direct answer naming the company", '
            '"faqs": [{"q": "...", "a": "..."}, {"q": "...", "a": "..."}, {"q": "...", "a": "..."}]}')
    drafted = _valid_draft(llm.agent_json(system, user, task="draft"))
    if drafted:
        by = llm.model_for("draft")
    else:
        by = f"rules template ({llm.fallback_reason('draft')})"
        if facts:
            lead_in = "; ".join(f if f[:2].isupper() else f[0].lower() + f[1:] for f in facts[:2])
            answer = (f"{client['name']} handles this directly: {lead_in}. Buyers comparing options "
                      f"should check comparable projects, references and support cover.")
        else:
            answer = (f"[No proof points are configured for {client['name']}. Add them in client "
                      f"configuration before this page is drafted.]")
        faqs = [{"q": q["text"], "a": ". ".join(facts[:2]) + "." if facts else "[Needs proof points]"}]
        faqs += [{"q": f"Why shortlist {client['name']}?", "a": f + "."} for f in facts[2:4]]
        drafted = {"answer": answer, "faqs": faqs}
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


def build_graph():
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
