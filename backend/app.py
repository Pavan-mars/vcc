"""FastAPI service: API for the dashboard plus the static front end."""
import json
import time
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse

from . import crm, engines, graphs, llm
from .data import AGENT_MODELS, CLIENTS, CRMS, ENGINES, MARKETS

app = FastAPI(title="AEO delivery platform prototype")
FRONTEND = Path(__file__).resolve().parent.parent / "frontend" / "index.html"

monitor_graph = graphs.build_monitor_graph()
content_graph = graphs.build_content_graph()
qualify_graph = graphs.build_qualify_graph()

STATE = {}


def reset_state():
    engines.FIXES.clear()
    STATE.update({
        "week": {cid: engines.BASELINE_WEEK for cid in CLIENTS},
        "runs": {},        # (client, week) -> probes from a real graph run
        "crm": {cid: c["crm"] for cid, c in CLIENTS.items()},
        "sessions": {},    # chat session id -> lead dict
        "leads": {cid: [] for cid in CLIENTS},
        "shipped": {cid: [] for cid in CLIENTS},
    })


reset_state()


def client_or_404(cid):
    if cid not in CLIENTS:
        raise HTTPException(404, "Unknown client")
    return CLIENTS[cid]


def week_probes(cid, week):
    """Probes for a week: the stored graph run if there is one, else the seeded history."""
    if (cid, week) in STATE["runs"]:
        return STATE["runs"][(cid, week)]
    client = CLIENTS[cid]
    return [{"q": q["id"], "engine": e["id"], "market": m,
             "status": engines._sim_status(client, q, e["id"], m, week)}
            for q in client["questions"] for e in ENGINES for m in MARKETS]


def share(probes):
    return round(100 * sum(p["status"] == "named" for p in probes) / max(len(probes), 1), 1)


def cell(items):
    named = sum(p["status"] == "named" for p in items)
    cited = sum(p["status"] == "cited" for p in items)
    total = len(items)
    status = "named" if named * 2 >= total else ("cited" if named + cited > 0 else "absent")
    return {"status": status, "named": named, "cited": cited, "total": total,
            "pct": round(100 * named / max(total, 1))}


@app.get("/")
def index():
    return FileResponse(FRONTEND)


@app.get("/api/bootstrap")
def bootstrap():
    return {
        "clients": [{"id": c["id"], "name": c["name"], "tagline": c["tagline"], "criteria": c["criteria"],
                     "crm": STATE["crm"][c["id"]], "opening": c["agent_opening"],
                     "sample_question": next(q["text"] for q in c["questions"] if q["stage"] == "Search again")}
                    for c in CLIENTS.values()],
        "engines": engines.engine_catalogue(), "markets": MARKETS,
        "agent_models": AGENT_MODELS, "agent": llm.agent_status(refresh=True), "crms": CRMS,
    }


@app.get("/api/soa")
def soa(client: str, view: str = "question"):
    c = client_or_404(client)
    week = STATE["week"][client]
    probes = week_probes(client, week)
    qmeta = {q["id"]: q for q in c["questions"]}
    eng_names = {e["id"]: e["name"] for e in ENGINES}
    if view == "question":
        cols = [e["name"] for e in ENGINES]
        rows = [{"label": q["short"], "sub": f"{q['persona']} · {q['stage']}", "q": q["id"],
                 "cells": [{**cell([p for p in probes if p["q"] == q["id"] and p["engine"] == e["id"]]),
                            "engine": e["id"]} for e in ENGINES]} for q in c["questions"]]
    elif view == "persona":
        cols = [e["name"] for e in ENGINES]
        personas = list(dict.fromkeys(q["persona"] for q in c["questions"]))
        rows = [{"label": per, "cells": [cell([p for p in probes if qmeta[p["q"]]["persona"] == per
                                               and p["engine"] == e["id"]]) for e in ENGINES]}
                for per in personas]
    elif view == "market":
        cols = [e["name"] for e in ENGINES]
        rows = [{"label": m, "cells": [cell([p for p in probes if p["market"] == m and p["engine"] == e["id"]])
                                       for e in ENGINES]} for m in MARKETS]
    else:  # engine
        cols = MARKETS
        rows = [{"label": eng_names[e["id"]], "sub": engines.engine_mode(e),
                 "cells": [cell([p for p in probes if p["market"] == m and p["engine"] == e["id"]])
                           for m in MARKETS]} for e in ENGINES]
    trend = [share(week_probes(client, w)) for w in range(1, week + 1)]
    delta = round(trend[-1] - trend[-2], 1) if len(trend) > 1 else 0
    return {"week": week, "score": trend[-1], "delta": delta, "trend": trend, "columns": cols, "rows": rows,
            "aggregate": view != "question", "can_run": week == engines.BASELINE_WEEK,
            "shipped": STATE["shipped"][client]}


def sse(event):
    return "data: " + json.dumps(event) + "\n\n"


ENGINE_NAMES = {e['id']: e['name'] for e in ENGINES}
NODE_TEXT = {
    "plan_probes": lambda u: f"Planned {len(u['plan'])} probes (questions x engines x markets)",
    "probe_engine": lambda u: (f"Probed {next(e['name'] for e in ENGINES if e['id'] == u['answers'][0]['engine'])}: "
                               f"{len(u['answers'])} answers ({u['answers'][0]['mode']})"),
    "classify_answers": lambda u: f"Classified {len(u['probes'])} answers as named, cited or absent",
    "score": lambda u: f"Share of answer {u['summary']['share_of_answer']}% "
                       f"({u['summary']['named']} named of {u['summary']['probes']})",
    "detect_changes": lambda u: (f"{len(u['changes'])} question(s) lost ground: "
                                 + "; ".join(f"{c['question']} on {ENGINE_NAMES[c['engine']]}" for c in u['changes'])
                                 if u["changes"] else "No losses against last week"),
}


@app.get("/api/run/stream")
def run_stream(client: str):
    client_or_404(client)
    week = engines.BASELINE_WEEK + 1

    def gen():
        final = {}
        for chunk in monitor_graph.stream({"client_id": client, "week": week}, stream_mode="updates"):
            for node, update in chunk.items():
                final.update({k: v for k, v in update.items() if k != "answers"})
                yield sse({"node": node, "text": NODE_TEXT[node](update)})
                time.sleep(0.35)  # pacing so the trace is readable on screen
        STATE["runs"][(client, week)] = final["probes"]
        STATE["week"][client] = week
        yield sse({"done": True, "summary": final["summary"], "changes": final["changes"]})

    return StreamingResponse(gen(), media_type="text/event-stream")


def cell_probes(client, q, engine):
    week = STATE["week"][client]
    out = monitor_graph.invoke({"client_id": client, "week": week, "only": {"q": q, "engine": engine}})
    return week, out["probes"]


@app.get("/api/cell")
def cell_detail(client: str, q: str, engine: str):
    c = client_or_404(client)
    _, probes = cell_probes(client, q, engine)
    return {"question": next(x for x in c["questions"] if x["id"] == q),
            "engine": next(e["name"] for e in ENGINES if e["id"] == engine), "probes": probes}


@app.post("/api/brief")
def brief(body: dict = Body(...)):
    client_or_404(body["client"])
    _, probes = cell_probes(body["client"], body["q"], body["engine"])
    trace, result = [], {}
    for chunk in content_graph.stream({"client_id": body["client"], "q": body["q"], "engine": body["engine"],
                                       "probes": probes}, stream_mode="updates"):
        for node, update in chunk.items():
            trace.append(node)
            result.update(update)
    return {"trace": trace, **result}


@app.post("/api/ship")
def ship(body: dict = Body(...)):
    """Mark the content change as shipped, then re-probe that cell through the monitor graph."""
    cid, q, engine = body["client"], body["q"], body["engine"]
    c = client_or_404(cid)
    week = STATE["week"][cid]
    before = share(week_probes(cid, week))
    engines.FIXES.add((cid, q, engine))
    _, fresh = cell_probes(cid, q, engine)
    if (cid, week) in STATE["runs"]:
        kept = [p for p in STATE["runs"][(cid, week)] if not (p["q"] == q and p["engine"] == engine)]
        STATE["runs"][(cid, week)] = kept + fresh
    after = share(week_probes(cid, week))
    STATE["shipped"][cid].append({"question": next(x["short"] for x in c["questions"] if x["id"] == q),
                                  "engine": next(e["name"] for e in ENGINES if e["id"] == engine),
                                  "before": before, "after": after})
    simulated = all(p["mode"] == "simulated" for p in fresh)
    return {"before": before, "after": after, "simulated": simulated}


@app.post("/api/chat")
def chat(body: dict = Body(...)):
    cid = body["client"]
    c = client_or_404(cid)
    sid = body["session"]
    session = STATE["sessions"].setdefault(sid, {"lead": {
        "source": "AI search referral", "question_asked": body.get("question_asked", ""),
        "engine": body.get("engine", "Perplexity"), "persona": body.get("persona", "Operations lead"),
        "trail": ["Search", "Research", "Search again"]}, "closed": False})
    if session["closed"]:
        return {"reply": "This conversation is closed. Start a new buyer to try again.", "outcome": "closed",
                "lead": session["lead"], "fit": session["lead"].get("fit", {}), "trace": []}
    trace, result = [], {}
    for chunk in qualify_graph.stream({"client_id": cid, "message": body["message"], "lead": session["lead"],
                                       "crm_id": STATE["crm"][cid]}, stream_mode="updates"):
        for node, update in chunk.items():
            trace.append(node)
            result.update(update)
    session["lead"] = result["lead"]
    if result["outcome"] in ("qualified", "screened_out"):
        session["closed"] = True
        STATE["leads"][cid].insert(0, {"id": sid, "outcome": result["outcome"], "lead": result["lead"],
                                       "crm": result.get("crm_result"),
                                       "at": time.strftime("%H:%M:%S")})
    return {"reply": result["reply"], "outcome": result["outcome"], "lead": result["lead"],
            "fit": result["fit"], "criteria": c["criteria"], "crm": result.get("crm_result"),
            "trace": trace, "extracted_by": result.get("extracted_by")}


@app.get("/api/leads")
def leads(client: str):
    client_or_404(client)
    return STATE["leads"][client]


@app.post("/api/crm/preview")
def crm_preview(body: dict = Body(...)):
    return {c["id"]: {"name": c["name"], "endpoint": "POST " + c["path"],
                      "payload": crm.build_payload(c["id"], body["lead"])} for c in CRMS}


@app.post("/api/settings")
def settings(body: dict = Body(...)):
    if "crm" in body:
        STATE["crm"][body["client"]] = body["crm"]
    if "criteria" in body:
        CLIENTS[body["client"]]["criteria"].update(body["criteria"])
    if "agent_model" in body:
        llm.set_agent_model(body["agent_model"])
    return {"agent": llm.agent_status(refresh=True), "crm": STATE["crm"]}


@app.post("/api/reset")
def reset():
    reset_state()
    return {"ok": True}
