"""Monitoring graph: plan -> probe each engine in parallel -> classify -> score -> detect changes."""
import operator
from typing import Annotated, Optional, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from ..config import CLIENTS, ENGINES, MARKETS
from ..connectors import engines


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


def build_graph():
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
