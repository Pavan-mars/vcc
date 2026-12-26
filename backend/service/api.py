"""Service layer: the API the console calls.

It loads client configuration, runs the agent graphs, records results in the store and
writes an audit event for every step. Modules, in the order of the delivery strategy:
question workspace, probe and monitoring, share-of-answer dashboard, content action,
qualifying agent, fit and routing, client onboarding, reporting and audit.
"""
import json
import re
import time
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse

from .. import config
from ..agents import content, monitoring, qualification
from ..config import AGENT_MODELS, BASELINE_WEEK, CLIENTS, CRMS, ENGINES, MARKETS, RUNS_PER_CELL
from ..config import LOSS_THRESHOLD
from ..connectors import crm, engines, publishing
from ..models import gateway
from ..store import audit, db
from ..store.db import STATE

app = FastAPI(title="AEO delivery platform prototype")
FRONTEND = Path(__file__).resolve().parents[2] / "frontend" / "index.html"

monitor_graph = monitoring.build_graph()
content_graph = content.build_graph()
qualify_graph = qualification.build_graph()

ENGINE_NAMES = {e["id"]: e["name"] for e in ENGINES}


def reset_state():
    config.reset_clients()
    engines.FIXES.clear()
    audit.reset()
    db.reset()


reset_state()


def client_or_404(cid):
    if cid not in CLIENTS:
        raise HTTPException(404, "Unknown client")
    return CLIENTS[cid]


def week_probes(cid, week):
    """Probes for a week: the stored graph run where there is one, seeded history for the rest."""
    client = CLIENTS[cid]
    live_ids = {q["id"] for q in client["questions"]}
    stored = [p for p in STATE["runs"].get((cid, week), []) if p["q"] in live_ids]
    have = {p["q"] for p in stored}
    return stored + [{"q": q["id"], "engine": e["id"], "market": m, "run": r,
                      "status": engines._sim_status(client, q, e["id"], m, week, r)}
                     for q in client["questions"] if q["id"] not in have
                     for e in ENGINES for m in MARKETS for r in range(RUNS_PER_CELL)]


def share(probes):
    return round(100 * sum(p["status"] == "named" for p in probes) / max(len(probes), 1), 1)


def run_spread(probes):
    """Share of answer computed separately for each run: the run-to-run spread behind the score."""
    runs = sorted({p["run"] for p in probes})
    return [share([p for p in probes if p["run"] == r]) for r in runs]


def cell(items):
    named = sum(p["status"] == "named" for p in items)
    cited = sum(p["status"] == "cited" for p in items)
    total = len(items)
    status = "named" if named * 2 >= total else ("cited" if named + cited > 0 else "absent")
    return {"status": status, "named": named, "cited": cited, "total": total,
            "pct": round(100 * named / max(total, 1))}


def loop_state(cid):
    """Where this client stands in the nine-step weekly delivery loop."""
    ran = STATE["week"][cid] > BASELINE_WEEK
    statuses = {b["status"] for b in STATE["briefs"][cid]}
    drafted = bool(statuses)
    approved = bool(statuses & {"approved", "verified"})
    verified = "verified" in statuses
    steps = [("Plan", ran), ("Probe", ran), ("Classify", ran), ("Score", ran), ("Detect", ran),
             ("Diagnose", drafted), ("Draft", drafted), ("Approve and ship", approved), ("Re-probe", verified)]
    return [{"name": n, "done": d} for n, d in steps]


@app.get("/")
def index():
    return FileResponse(FRONTEND)


@app.get("/api/bootstrap")
def bootstrap():
    return {
        "clients": [{"id": c["id"], "name": c["name"], "tagline": c["tagline"], "criteria": c["criteria"],
                     "crm": STATE["crm"][c["id"]], "opening": c["agent_opening"],
                     "sample_question": next((q["text"] for q in c["questions"] if q["stage"] == "Search again"),
                                             c["questions"][0]["text"])}
                    for c in CLIENTS.values()],
        "engines": engines.engine_catalogue(), "markets": MARKETS,
        "agent_models": AGENT_MODELS, "agent": gateway.agent_status(refresh=True), "routes": gateway.routes(),
        "crms": CRMS, "personas": config.PERSONAS, "stages": config.STAGES,
        "verticals": list(qualification.VERTICAL_WORDS), "scopes": list(qualification.SCOPE_WORDS),
    }


# ------------------------------------------------------------ 1. question workspace


@app.get("/api/questions")
def questions(client: str):
    return client_or_404(client)["questions"]


@app.post("/api/questions")
def add_question(body: dict = Body(...)):
    c = client_or_404(body["client"])
    text = (body.get("text") or "").strip()
    if len(text) < 8:
        raise HTTPException(400, "Enter the buyer question in full")
    n = 1 + max([int(q["id"][1:]) for q in c["questions"]] or [0])
    q = {"id": f"q{n}", "text": text, "short": (body.get("short") or text.rstrip("?"))[:48].strip(),
         "persona": body.get("persona") or config.PERSONAS[0], "stage": body.get("stage") or config.STAGES[0],
         "bias": 0.0}
    c["questions"].append(q)
    audit.log(c["id"], "Service", "strategist", "Question added", q["text"])
    return q


@app.post("/api/questions/delete")
def delete_question(body: dict = Body(...)):
    c = client_or_404(body["client"])
    if len(c["questions"]) <= 1:
        raise HTTPException(400, "A client needs at least one question")
    gone = [q for q in c["questions"] if q["id"] == body["id"]]
    c["questions"][:] = [q for q in c["questions"] if q["id"] != body["id"]]
    for q in gone:
        audit.log(c["id"], "Service", "strategist", "Question removed", q["text"])
    return {"ok": True}


# ------------------------------------------------------------ 2 and 3. monitoring and dashboard


@app.get("/api/soa")
def soa(client: str, view: str = "question"):
    c = client_or_404(client)
    week = STATE["week"][client]
    probes = week_probes(client, week)
    qmeta = {q["id"]: q for q in c["questions"]}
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
        rows = [{"label": e["name"], "sub": engines.engine_mode(e),
                 "cells": [cell([p for p in probes if p["market"] == m and p["engine"] == e["id"]])
                           for m in MARKETS]} for e in ENGINES]
    trend = [share(week_probes(client, w)) for w in range(1, week + 1)]
    delta = round(trend[-1] - trend[-2], 1) if len(trend) > 1 else 0
    return {"week": week, "score": trend[-1], "delta": delta, "trend": trend, "columns": cols, "rows": rows,
            "aggregate": view != "question", "can_run": week == BASELINE_WEEK, "samples": len(probes),
            "runs": RUNS_PER_CELL, "by_run": run_spread(probes),
            "shipped": STATE["shipped"][client], "changes": STATE["changes"][client], "loop": loop_state(client)}


def sse(event):
    return "data: " + json.dumps(event) + "\n\n"


NODE_TEXT = {
    "plan_probes": lambda u: f"Planned {len(u['plan'])} probes (questions x engines x markets x {RUNS_PER_CELL} runs)",
    "probe_engine": lambda u: (f"Probed {ENGINE_NAMES[u['answers'][0]['engine']]}: "
                               f"{len(u['answers'])} answers ({u['answers'][0]['mode']})"),
    "classify_answers": lambda u: f"Classified {len(u['probes'])} answers as named, cited or absent",
    "score": lambda u: f"Share of answer {u['summary']['share_of_answer']}% "
                       f"({u['summary']['named']} named of {u['summary']['probes']})",
    "detect_changes": lambda u: (f"{len(u['changes'])} question(s) lost ground: "
                                 + "; ".join(f"{c['question']} on {ENGINE_NAMES[c['engine']]}" for c in u['changes'])
                                 if u["changes"] else "No losses against last week")
                                + f". {u['noise_cells']} cell(s) moved within run-to-run noise and were not flagged",
}


@app.get("/api/run/stream")
def run_stream(client: str):
    client_or_404(client)
    week = BASELINE_WEEK + 1

    def gen():
        final = {}
        for chunk in monitor_graph.stream({"client_id": client, "week": week}, stream_mode="updates"):
            for node, update in chunk.items():
                final.update({k: v for k, v in update.items() if k != "answers"})
                text = NODE_TEXT[node](update)
                audit.log(client, "Agents", "monitoring graph", node, text)
                yield sse({"node": node, "text": text})
                time.sleep(0.35)  # pacing so the trace is readable on screen
        STATE["runs"][(client, week)] = final["probes"]
        STATE["week"][client] = week
        STATE["changes"][client] = final["changes"]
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
    brief = next((b for b in STATE["briefs"][client] if b["q"] == q and b["engine"] == engine), None)
    return {"question": next(x for x in c["questions"] if x["id"] == q),
            "engine": ENGINE_NAMES[engine], "probes": probes, "brief": brief}


# ------------------------------------------------------------ 4. content action


@app.get("/api/briefs")
def briefs(client: str):
    client_or_404(client)
    return STATE["briefs"][client]


@app.post("/api/brief")
def brief(body: dict = Body(...)):
    cid, q, engine = body["client"], body["q"], body["engine"]
    c = client_or_404(cid)
    _, probes = cell_probes(cid, q, engine)
    trace, result = [], {}
    for chunk in content_graph.stream({"client_id": cid, "q": q, "engine": engine, "probes": probes},
                                      stream_mode="updates"):
        for node, update in chunk.items():
            trace.append(node)
            result.update(update)
    rec = {"id": db.next_id("b"), "client": cid, "q": q, "engine": engine, "status": "draft",
           "question": next(x["short"] for x in c["questions"] if x["id"] == q),
           "engine_name": ENGINE_NAMES[engine], "created": time.strftime("%H:%M:%S"), "trace": trace, **result}
    STATE["briefs"][cid][:] = [b for b in STATE["briefs"][cid]
                               if not (b["q"] == q and b["engine"] == engine and b["status"] != "verified")]
    STATE["briefs"][cid].insert(0, rec)
    audit.log(cid, "Agents", "content graph", "Brief drafted",
              f"{rec['question']} on {rec['engine_name']}", model=result.get("drafted_by"))
    return rec


def brief_or_404(cid, bid):
    client_or_404(cid)
    rec = next((b for b in STATE["briefs"][cid] if b["id"] == bid), None)
    if not rec:
        raise HTTPException(404, "Unknown brief")
    return rec


@app.post("/api/brief/approve")
def approve(body: dict = Body(...)):
    rec = brief_or_404(body["client"], body["id"])
    if rec["status"] != "draft":
        raise HTTPException(409, "Only a draft can be approved")
    rec.update(status="approved", approved_by=body.get("reviewer") or "MARS reviewer",
               approved_at=time.strftime("%H:%M:%S"))
    audit.log(rec["client"], "Service", rec["approved_by"], "Brief approved",
              f"{rec['question']} on {rec['engine_name']}")
    return rec


@app.post("/api/ship")
def ship(body: dict = Body(...)):
    """Publish an approved brief, then re-probe that cell through the monitoring graph."""
    rec = brief_or_404(body["client"], body["id"])
    if rec["status"] != "approved":
        raise HTTPException(409, "A reviewer must approve the brief before it ships")
    cid, q, engine = rec["client"], rec["q"], rec["engine"]
    week = STATE["week"][cid]
    before = share(week_probes(cid, week))
    rec["publish"] = publishing.publish(CLIENTS[cid], rec)
    audit.log(cid, "Connectors", "publishing", f"Publish ({rec['publish']['mode']})",
              f"{len(rec['publish']['actions'])} placement(s) for {rec['question']}")
    engines.FIXES.add((cid, q, engine))
    _, fresh = cell_probes(cid, q, engine)
    if (cid, week) in STATE["runs"]:
        kept = [p for p in STATE["runs"][(cid, week)] if not (p["q"] == q and p["engine"] == engine)]
        STATE["runs"][(cid, week)] = kept + fresh
    after = share(week_probes(cid, week))
    simulated = all(p["mode"] == "simulated" for p in fresh)
    rec.update(status="verified", before=before, after=after, simulated=simulated)
    STATE["shipped"][cid].append({"question": rec["question"], "engine": rec["engine_name"],
                                  "before": before, "after": after})
    audit.log(cid, "Agents", "monitoring graph", "Re-probe after content change",
              f"Share of answer {before}% to {after}%")
    return rec


# ------------------------------------------------------------ 5 and 6. qualifying agent, fit and routing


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
                                       "crm": result.get("crm_result"), "at": time.strftime("%H:%M:%S")})
        who = result["lead"].get("company") or result["lead"].get("vertical") or "buyer"
        if result["outcome"] == "qualified":
            audit.log(cid, "Connectors", "CRM adapter",
                      f"Lead routed ({result['crm_result']['mode']})", f"{who} to {result['crm_result']['crm']}")
        else:
            failed = ", ".join(k for k, v in result["fit"].items() if v is False)
            audit.log(cid, "Agents", "qualification graph", "Buyer screened out", f"{who}: failed {failed}")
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


# ------------------------------------------------------------ 7. client onboarding


@app.post("/api/clients")
def onboard(body: dict = Body(...)):
    name = (body.get("name") or "").strip()
    texts = [t.strip() for t in body.get("questions") or [] if t and t.strip()]
    if len(name) < 2 or not texts:
        raise HTTPException(400, "A client needs a name and at least one buyer question")
    cid = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "client"
    if cid in CLIENTS:
        raise HTTPException(409, "A client with this name already exists")
    crm_id = body.get("crm") if body.get("crm") in {c["id"] for c in CRMS} else CRMS[0]["id"]
    persona, stage = config.PERSONAS[0], config.STAGES[0]
    CLIENTS[cid] = {
        "id": cid, "name": name, "tagline": body.get("tagline") or "Onboarded in this session",
        "domain": (body.get("domain") or cid + ".example").strip().lower(), "aliases": [name],
        "competitors": [x.strip() for x in body.get("competitors") or [] if x.strip()],
        "sources": list(config.DEFAULT_SOURCES),
        "proof_points": [x.strip().rstrip(".") for x in body.get("proof_points") or [] if x.strip()],
        "questions": [{"id": f"q{i + 1}", "text": t, "short": t.rstrip("?")[:48].strip(), "persona": persona,
                       "stage": stage, "bias": 0.0} for i, t in enumerate(texts)],
        "criteria": {"min_staff": int(body.get("min_staff") or 0),
                     "verticals": body.get("verticals") or [], "scopes": body.get("scopes") or []},
        "agent_opening": "Hi, thanks for stopping by. What are you trying to fix?", "crm": crm_id,
    }
    db.ensure_client(cid)
    audit.log(cid, "Service", "MARS delivery", "Client onboarded",
              f"{len(texts)} question(s), CRM {crm_id}, {len(ENGINES)} engines, {len(MARKETS)} markets")
    return {"id": cid}


@app.post("/api/settings")
def settings(body: dict = Body(...)):
    if "crm" in body:
        STATE["crm"][body["client"]] = body["crm"]
        audit.log(body["client"], "Service", "MARS delivery", "CRM connector changed", body["crm"])
    if "criteria" in body:
        CLIENTS[body["client"]]["criteria"].update(body["criteria"])
        audit.log(body["client"], "Service", "MARS delivery", "Fit criteria changed", json.dumps(body["criteria"]))
    if "agent_model" in body:
        gateway.set_agent_model(body["agent_model"])
    return {"agent": gateway.agent_status(refresh=True), "routes": gateway.routes(), "crm": STATE["crm"]}


# ------------------------------------------------------------ 8. reporting and audit


@app.get("/api/report")
def report(client: str):
    c = client_or_404(client)
    week = STATE["week"][client]
    probes = week_probes(client, week)
    prev = share(week_probes(client, week - 1))
    qmeta = {q["id"]: q for q in c["questions"]}
    cells = {}
    for p in probes:
        cells.setdefault((p["q"], p["engine"]), []).append(p)
    near = [{"question": qmeta[q]["short"], "engine": ENGINE_NAMES[e]}
            for (q, e), items in cells.items() if cell(items)["status"] == "cited"]
    live = sum(engines.engine_mode(e) == "live" for e in ENGINES)
    return {
        "client": c["name"], "week": week, "score": share(probes), "delta": round(share(probes) - prev, 1),
        "probes": len(probes), "named": sum(p["status"] == "named" for p in probes),
        "cited": sum(p["status"] == "cited" for p in probes),
        "absent": sum(p["status"] == "absent" for p in probes),
        "by_engine": [{"name": e["name"], "pct": cell([p for p in probes if p["engine"] == e["id"]])["pct"]}
                      for e in ENGINES],
        "by_market": [{"name": m, "pct": cell([p for p in probes if p["market"] == m])["pct"]} for m in MARKETS],
        "losses": STATE["changes"][client], "near": near[:8], "near_total": len(near),
        "actions": [{"question": b["question"], "engine": b["engine_name"], "status": b["status"],
                     "before": b.get("before"), "after": b.get("after")} for b in STATE["briefs"][client]],
        "leads": {"qualified": sum(x["outcome"] == "qualified" for x in STATE["leads"][client]),
                  "screened_out": sum(x["outcome"] == "screened_out" for x in STATE["leads"][client])},
        "runs": RUNS_PER_CELL, "by_run": run_spread(probes),
        "method": (f"{len(c['questions'])} questions x {len(ENGINES)} engines x {len(MARKETS)} markets x "
                   f"{RUNS_PER_CELL} runs. A loss is flagged when a cell's named rate falls by more than "
                   f"{round(100 * LOSS_THRESHOLD)} points. {live} of {len(ENGINES)} engines probed live; "
                   f"the rest are simulated."),
    }


@app.get("/api/audit")
def audit_log(client: str):
    client_or_404(client)
    return audit.recent(client)


@app.post("/api/reset")
def reset():
    reset_state()
    return {"ok": True}
