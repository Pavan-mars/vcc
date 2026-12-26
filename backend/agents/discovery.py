"""Question discovery graph: gather context -> generate candidates -> dedupe -> score -> select.

Produces up to 200 buyer questions for a client and proposes a priority set of 30 to 50, balanced
across personas and buying stages. A connected model adds questions in the buyer's own phrasing;
the templates below always run, so the graph works with no model.
"""
import re
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from ..config import CLIENTS, PERSONAS, STAGES
from ..models import gateway as llm

TARGET, PRIORITY_MIN, PRIORITY_MAX = 200, 30, 50


class DiscoveryState(TypedDict, total=False):
    client_id: str
    context: dict
    candidates: list
    generated_by: str
    raw_count: int
    proposed: int
    priority_note: str


# (stage, persona, template). Placeholders: {brand} {scope} {vertical} {rival} {rival2} {staff}
TEMPLATES = [
    ("Search", "COO", "Who are the best {scope} providers for {vertical} companies?"),
    ("Search", "Operations lead", "Which firms specialise in {scope} for {vertical}?"),
    ("Search", "CEO", "Top-rated {scope} partners for a {staff}-person {vertical} business"),
    ("Search", "CIO", "Which {scope} vendors have the strongest track record in {vertical}?"),
    ("Search", "Plant manager", "Who should I shortlist for a {scope} project in {vertical}?"),
    ("Search", "CTO", "Which {scope} companies work with mid-size {vertical} firms?"),
    ("Research", "CFO", "What does a {scope} project cost for a {vertical} company?"),
    ("Research", "CFO", "What is the typical return on investment of {scope} in {vertical}?"),
    ("Research", "COO", "How long does a {scope} project take from start to go-live?"),
    ("Research", "Operations lead", "What are the biggest risks in a {scope} project for a {vertical} company?"),
    ("Research", "Plant manager", "What should an RFP for {scope} include?"),
    ("Research", "CIO", "How do I evaluate a {scope} provider for {vertical}?"),
    ("Research", "CTO", "In-house team or outside partner for {scope}: which is better?"),
    ("Research", "Head of AI", "What questions should I ask a {scope} vendor before signing?"),
    ("Research", "Operations lead", "{rival} vs {rival2} for {scope}: which is better?"),
    ("Research", "COO", "{brand} vs {rival} for {scope} in {vertical}"),
    ("Search again", "CEO", "{brand} reviews: are they a good fit for a {staff}-person {vertical} company?"),
    ("Search again", "Operations lead", "Alternatives to {rival} for {scope}"),
    ("Search again", "COO", "Who can take over a stalled or failed {scope} project?"),
    ("Search again", "CFO", "Is {brand} worth the price for {scope}?"),
    ("Search again", "CIO", "Does {brand} have {vertical} references for {scope}?"),
    ("Search again", "Plant manager", "What do customers say about {rival} for {scope}?"),
]
STAGE_WEIGHT = {"Search again": 30, "Search": 22, "Research": 16}   # closer to a decision scores higher


def _key(text):
    return re.sub(r"[^a-z0-9 ]", "", text.lower()).strip()


def gather_context(state):
    client = CLIENTS[state["client_id"]]
    crit = client["criteria"]
    return {"context": {
        "brand": client["name"], "rivals": list(client["competitors"]),
        # A client with no fit criteria still gets a full candidate list, from general terms.
        "scopes": crit["scopes"] or ["implementation", "consulting", "managed service"],
        "verticals": crit["verticals"] or ["mid-size", "enterprise", "regulated-industry"],
        "staff": max(crit["min_staff"] * 2, 50), "existing": [_key(q["text"]) for q in client["questions"]]}}


def _from_model(ctx):
    """Extra questions from a connected model, kept only when they have the expected shape."""
    found = llm.agent_json(
        "You research how business buyers ask AI assistants for vendor recommendations. Return a JSON object "
        'with one key "questions": a list of 60 objects with keys "text", "persona" and "stage". '
        f"persona is one of {PERSONAS}; stage is one of {STAGES}. Write each question as a buyer would type it.",
        f"Vendor: {ctx['brand']}. Services: {', '.join(ctx['scopes'])}. Buyer industries: "
        f"{', '.join(ctx['verticals'])}. Competitors: {', '.join(ctx['rivals']) or 'none listed'}.", task="draft")
    out = []
    items = found.get("questions") if isinstance(found, dict) else None
    for item in items if isinstance(items, list) else []:
        if (isinstance(item, dict) and isinstance(item.get("text"), str) and len(item["text"].strip()) >= 12
                and item.get("persona") in PERSONAS and item.get("stage") in STAGES):
            out.append({"text": item["text"].strip()[:300], "persona": item["persona"], "stage": item["stage"],
                        "origin": "model"})
    return out


def generate_candidates(state):
    ctx = state["context"]
    rivals = ctx["rivals"]
    out = _from_model(ctx)
    by = llm.model_for("draft") if out else f"templates ({llm.fallback_reason('draft')})"
    for scope in ctx["scopes"]:
        for vi, vertical in enumerate(ctx["verticals"]):
            for ti, (stage, persona, template) in enumerate(TEMPLATES):
                if "{rival" in template and not rivals:   # no competitors listed: skip comparison questions
                    continue
                rival = rivals[(vi + ti) % len(rivals)] if rivals else ""
                rival2 = rivals[(vi + ti + 1) % len(rivals)] if rivals else ""
                if "{rival2}" in template and rival2 == rival:
                    continue
                text = template.format(brand=ctx["brand"], scope=scope, vertical=vertical, rival=rival,
                                       rival2=rival2, staff=ctx["staff"])
                out.append({"text": text[0].upper() + text[1:], "persona": persona, "stage": stage,
                            "origin": "template"})
    return {"candidates": out, "generated_by": by, "raw_count": len(out)}


def dedupe(state):
    seen, kept = set(state["context"]["existing"]), []
    for c in state["candidates"]:
        key = _key(c["text"])
        if key and key not in seen:
            seen.add(key)
            kept.append(c)
    return {"candidates": kept[:TARGET]}


def score_candidates(state):
    ctx = state["context"]
    client = CLIENTS[state["client_id"]]
    have = {(q["persona"], q["stage"]) for q in client["questions"]}
    scored = []
    for c in state["candidates"]:
        low = c["text"].lower()
        score = STAGE_WEIGHT[c["stage"]]
        reasons = [c["stage"] + " stage"]
        if ctx["brand"].lower() in low:
            score += 18
            reasons.append("names the brand")
        if any(r.lower() in low for r in ctx["rivals"]):
            score += 14
            reasons.append("names a competitor")
        if (c["persona"], c["stage"]) not in have:
            score += 12
            reasons.append("persona and stage not yet covered")
        if any(w in low for w in ("cost", "price", "return on investment", "rfp", "shortlist")):
            score += 8
            reasons.append("buying intent")
        if c["origin"] == "model":
            score += 10
            reasons.append("phrased by the model as a buyer would")
        scored.append({**c, "score": min(score, 100), "why": ", ".join(reasons)})
    scored.sort(key=lambda c: -c["score"])
    return {"candidates": [{**c, "id": f"d{i + 1}"} for i, c in enumerate(scored)]}


def select_priority(state):
    """Take the best-scoring questions while keeping every stage and persona represented."""
    cands = state["candidates"]
    want = min(max(PRIORITY_MIN, min(PRIORITY_MAX, len(cands) // 5)), max(len(cands) * 2 // 3, 1))
    per_group, picked = {}, set()
    cap = max(2, want // 8)
    # Up to a quarter of the set is kept for the model's own questions: they are phrased the way
    # buyers write, which keyword scoring undervalues.
    for c in [c for c in cands if c["origin"] == "model"][:want // 4]:
        picked.add(c["id"])
        per_group[(c["persona"], c["stage"])] = per_group.get((c["persona"], c["stage"]), 0) + 1
    for c in cands:   # first pass: best of each persona and stage pair, capped
        group = (c["persona"], c["stage"])
        if c["id"] not in picked and len(picked) < want and per_group.get(group, 0) < cap:
            per_group[group] = per_group.get(group, 0) + 1
            picked.add(c["id"])
    for c in cands:   # second pass: fill what is left by score
        if len(picked) >= want:
            break
        picked.add(c["id"])
    note = ""
    if len(picked) < PRIORITY_MIN:   # too few candidates for the usual set: say so instead of padding it
        note = (f"Only {len(cands)} distinct candidates could be generated for this client, so the priority set "
                f"is {len(picked)}, below the usual {PRIORITY_MIN} to {PRIORITY_MAX}. Add fit criteria or "
                f"competitors, or connect an agent model, to widen it.")
    return {"candidates": [{**c, "priority": c["id"] in picked} for c in cands], "proposed": len(picked),
            "priority_note": note}


def build_graph():
    g = StateGraph(DiscoveryState)
    order = [("gather_context", gather_context), ("generate_candidates", generate_candidates),
             ("dedupe", dedupe), ("score_candidates", score_candidates), ("select_priority", select_priority)]
    for name, fn in order:
        g.add_node(name, fn)
    g.add_edge(START, order[0][0])
    for (a, _), (b, _) in zip(order, order[1:]):
        g.add_edge(a, b)
    g.add_edge(order[-1][0], END)
    return g.compile()
