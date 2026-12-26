"""Monitoring graph: plan -> probe each engine in parallel -> classify -> score -> detect changes."""
import operator
import os
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated, Optional, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from ..config import CLIENTS, ENGINES, LOSS_THRESHOLD, MARKETS, RUNS_PER_CELL
from ..connectors import engines
from ..service import measure


# Seconds a live run may spend calling one engine (engines run side by side).
RUN_BUDGET = float(os.environ.get("AEO_RUN_BUDGET_SECONDS", "200"))

class MonitorState(TypedDict, total=False):
    client_id: str
    week: int
    only: Optional[dict]          # {"q": id, "engine": id} to re-probe a single cell
    previous: list                # last week's stored observations, for change detection
    questions: dict               # snapshot taken at planning, so edits cannot break a run
    plan: list
    answers: Annotated[list, operator.add]
    failed: Annotated[list, operator.add]   # probes that returned no answer (real brands only)
    probes: list
    summary: dict
    changes: list
    noise_cells: int


def plan_probes(state):
    client = CLIENTS[state["client_id"]]
    only = state.get("only") or {}
    questions = {q["id"]: dict(q) for q in client["questions"]}
    plan = [{"q": qid, "engine": e["id"], "market": m, "run": r}
            for qid in questions for e in engines.engines_for(client) for m in MARKETS for r in range(RUNS_PER_CELL)
            if only.get("q", qid) == qid and only.get("engine", e["id"]) == e["id"]]
    if not only:
        # The cap is enforced on this exact plan, so a question added after the request was
        # accepted cannot take the run over it.
        calls = {}
        for item in plan:
            calls[item["engine"]] = calls.get(item["engine"], 0) + 1
        refusal = measure.budget_refusal(client, calls)
        if refusal:
            raise measure.OverBudget(refusal)
    return {"plan": plan, "questions": questions}


def fan_out(state):
    by_engine = {}
    for item in state["plan"]:
        by_engine.setdefault(item["engine"], []).append(item)
    return [Send("probe_engine", {"client_id": state["client_id"], "week": state["week"],
                                  "engine": eid, "items": items, "questions": state["questions"]})
            for eid, items in by_engine.items()]


def probe_engine(task):
    engine = next(e for e in ENGINES if e["id"] == task["engine"])
    qs = task["questions"]
    deadline = time.time() + RUN_BUDGET

    def one(item):
        # Calls not started when the time budget runs out are reported as not measured, so a long
        # live run still records the answers it did collect before the host cuts it off.
        if live and time.time() > deadline:
            return item, {"error": "run time budget reached before this call"}
        return item, engines.probe(task["client_id"], qs[item["q"]], engine, item["market"], task["week"], item["run"])

    # Live calls wait on the network, so they run side by side; simulated answers are instant.
    live = bool(CLIENTS[task["client_id"]].get("live_only"))
    if live:
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(one, task["items"]))
    else:
        results = [one(item) for item in task["items"]]
    out = [{**item, **ans} for item, ans in results if ans.get("text")]
    failed = [{**item, "error": ans.get("error", "no answer")} for item, ans in results if not ans.get("text")]
    return {"answers": out, "failed": failed}


def classify_answers(state):
    probes = [{**a, **engines.classify(state["client_id"], a)} for a in state.get("answers") or []]
    return {"probes": probes}


def score(state):
    probes = state["probes"]
    named = sum(p["status"] == "named" for p in probes)
    per_run = {}
    for p in probes:
        per_run.setdefault(p["run"], []).append(p["status"] == "named")
    by_run = [round(100 * sum(v) / len(v), 1) for _, v in sorted(per_run.items())]
    return {"summary": {"probes": len(probes), "named": named, "runs": len(by_run), "by_run": by_run,
                        "cited": sum(p["status"] == "cited" for p in probes),
                        "absent": sum(p["status"] == "absent" for p in probes),
                        "live": sum(p["mode"] == "live" for p in probes),
                        "fell_back": sum(bool(p.get("fallback")) for p in probes),
                        "failed": len(state.get("failed") or []),
                        "share_of_answer": round(100 * named / max(len(probes), 1), 1)}}


def detect_changes(state):
    """Compare each question x engine cell's named rate with last week's stored observations.

    Only probes that were also observed last week are compared, so a new question has no baseline
    and is not flagged. A cell is flagged only when its rate falls by more than LOSS_THRESHOLD, so
    a probe or two landing differently between runs is not reported as a loss.
    """
    qs = state["questions"]
    prev = {(p["q"], p["engine"], p["market"], p["run"]): p["status"] for p in state.get("previous") or []}
    cells = {}
    for p in state["probes"]:
        key = (p["q"], p["engine"], p["market"], p["run"])
        if key in prev:
            cells.setdefault((p["q"], p["engine"]), []).append((p["status"], prev[key]))
    changes, noise = [], 0
    for (qid, eid), pairs in cells.items():
        now = sum(a == "named" for a, _ in pairs) / len(pairs)
        before = sum(b == "named" for _, b in pairs) / len(pairs)
        if before - now > LOSS_THRESHOLD:
            changes.append({"q": qid, "engine": eid, "question": qs[qid]["short"], "samples": len(pairs),
                            "before": round(100 * before), "now": round(100 * now), "type": "dropped"})
        elif now != before:
            noise += 1
    return {"changes": changes, "noise_cells": noise}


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
