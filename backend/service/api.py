"""Service layer: the API the console calls.

It loads client configuration, runs the agent graphs, records results in the store and
writes an audit event for every step. Modules, in the order of the delivery strategy:
question workspace, probe and monitoring, share-of-answer dashboard, content action,
qualifying agent, fit and routing, client onboarding, reporting and audit.

There is no sign-in: the service is a single-operator prototype meant to run on localhost.
Requests from other origins are refused, and anything that launches probes or changes
state is a POST.
"""
import json
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from .. import config
from ..agents import content, monitoring, qualification
from ..config import AGENT_MODELS, BASELINE_WEEK, CLIENTS, CRMS, ENGINES, LOSS_THRESHOLD, MARKETS, RUNS_PER_CELL
from ..connectors import crm, engines, publishing
from ..models import gateway
from ..store import audit, db
from ..store.db import STATE

app = FastAPI(title="AEO delivery platform prototype")
ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend" / "index.html"
PUBLIC = ROOT / "public"   # pitch deck and strategy document; Vercel serves this folder itself

monitor_graph = monitoring.build_graph()
content_graph = content.build_graph()
qualify_graph = qualification.build_graph()

ENGINE_NAMES = {e["id"]: e["name"] for e in ENGINES}
CRM_IDS = {c["id"] for c in CRMS}
SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

LOCK = threading.RLock()          # guards check-then-change sequences on shared state
_session_locks = {}               # one lock per buyer conversation, so a turn is processed once


@app.middleware("http")
async def same_origin_only(request: Request, call_next):
    """Refuse API calls made by another site's page in the operator's browser."""
    if request.url.path.startswith("/api/"):
        origin = request.headers.get("origin")
        site = request.headers.get("sec-fetch-site")
        if (origin and urlsplit(origin).netloc != request.headers.get("host")) or \
                site not in (None, "same-origin", "none"):
            return JSONResponse({"detail": "Cross-origin requests are not accepted"}, status_code=403)
    return await call_next(request)


def share(probes):
    return round(100 * sum(p["status"] == "named" for p in probes) / max(len(probes), 1), 1)


def seeded_probes(cid, week):
    """Illustrative history for a client's starting questions (statuses only, no answer text)."""
    client = CLIENTS[cid]
    return [{"q": q["id"], "engine": e["id"], "market": m, "run": r,
             "status": engines._sim_status(client, q, e["id"], m, week, r)}
            for q in client["questions"] for e in ENGINES for m in MARKETS for r in range(RUNS_PER_CELL)]


def ensure(cid):
    """Give a client its store entries: frozen scores for past weeks and observations for this week."""
    db.ensure_client(cid)
    if not STATE["scores"][cid]:
        STATE["scores"][cid].update({w: share(seeded_probes(cid, w)) for w in range(1, BASELINE_WEEK)})
        STATE["runs"][(cid, BASELINE_WEEK)] = seeded_probes(cid, BASELINE_WEEK)


def reset_state():
    with LOCK:
        config.reset_clients()
        engines.FIXES.clear()
        audit.reset()
        db.reset()
        _session_locks.clear()
        for cid in CLIENTS:
            ensure(cid)


reset_state()


def client_or_404(cid):
    if cid not in CLIENTS:
        raise HTTPException(404, "Unknown client")
    return CLIENTS[cid]


def question_or_404(client, qid):
    q = next((x for x in client["questions"] if x["id"] == qid), None)
    if not q:
        raise HTTPException(404, "Unknown question")
    return q


def engine_or_404(eid):
    if eid not in ENGINE_NAMES:
        raise HTTPException(404, "Unknown engine")
    return eid


def week_probes(cid, week):
    """What was observed for a week. A question added since then has no probes until the next run."""
    live_ids = {q["id"] for q in CLIENTS[cid]["questions"]}
    return [p for p in STATE["runs"].get((cid, week), []) if p["q"] in live_ids]


def run_spread(probes):
    """Share of answer computed separately for each run: the run-to-run spread behind the score."""
    runs = sorted({p["run"] for p in probes})
    return [share([p for p in probes if p["run"] == r]) for r in runs] or [0]


def cell(items):
    named = sum(p["status"] == "named" for p in items)
    cited = sum(p["status"] == "cited" for p in items)
    total = len(items)
    if not total:
        status = "unprobed"
    else:
        status = "named" if named * 2 >= total else ("cited" if named + cited > 0 else "absent")
    return {"status": status, "named": named, "cited": cited, "total": total,
            "pct": round(100 * named / max(total, 1))}


def loop_state(cid):
    """Where this client stands in the weekly delivery loop, judged on this week's latest brief."""
    week = STATE["week"][cid]
    ran = week > BASELINE_WEEK
    cur = next((b for b in STATE["briefs"][cid] if b["week"] == week), None)
    status = cur["status"] if cur else None
    steps = [("Plan", ran), ("Probe", ran), ("Classify", ran), ("Score", ran), ("Detect", ran),
             ("Diagnose", bool(cur)), ("Draft", bool(cur)),
             ("Approve and ship", status in ("shipped", "verified")), ("Re-probe", status == "verified")]
    return [{"name": n, "done": d} for n, d in steps]


@app.get("/")
def index():
    return FileResponse(FRONTEND)


@app.get("/deck.html")
def deck():
    return FileResponse(PUBLIC / "deck.html")


@app.get("/strategy.pdf")
def strategy():
    return FileResponse(PUBLIC / "strategy.pdf", media_type="application/pdf")


@app.get("/api/bootstrap")
def bootstrap():
    return {
        "clients": [{"id": c["id"], "name": c["name"], "tagline": c["tagline"], "criteria": c["criteria"],
                     "crm": STATE["crm"][c["id"]], "opening": c["agent_opening"],
                     "sample_question": next((q["text"] for q in c["questions"] if q["stage"] == "Search again"),
                                             c["questions"][0]["text"])}
                    for c in list(CLIENTS.values())],
        "engines": engines.engine_catalogue(), "markets": MARKETS,
        "agent_models": AGENT_MODELS, "agent": gateway.agent_status(refresh=True), "routes": gateway.routes(),
        "crms": CRMS, "personas": config.PERSONAS, "stages": config.STAGES,
        "verticals": list(qualification.VERTICAL_WORDS), "scopes": list(qualification.SCOPE_WORDS),
    }


# ------------------------------------------------------------ 1. question workspace


@app.get("/api/questions")
def questions(client: str):
    c = client_or_404(client)
    probed = {p["q"] for p in week_probes(client, STATE["week"][client])}
    return [{**q, "probed": q["id"] in probed} for q in c["questions"]]


@app.post("/api/questions")
def add_question(body: dict = Body(...)):
    c = client_or_404(body.get("client"))
    text = str(body.get("text") or "").strip()
    if len(text) < 8:
        raise HTTPException(400, "Enter the buyer question in full")
    with LOCK:
        STATE["qseq"][c["id"]] += 1   # ids are never reused, so a new question cannot inherit old answers
        q = {"id": f"q{STATE['qseq'][c['id']]}", "text": text[:300],
             "short": str(body.get("short") or text.rstrip("?"))[:48].strip(),
             "persona": body.get("persona") if body.get("persona") in config.PERSONAS else config.PERSONAS[0],
             "stage": body.get("stage") if body.get("stage") in config.STAGES else config.STAGES[0],
             "bias": 0.0}
        c["questions"].append(q)
    audit.log(c["id"], "Service", "strategist", "Question added", q["text"])
    return q


@app.post("/api/questions/delete")
def delete_question(body: dict = Body(...)):
    c = client_or_404(body.get("client"))
    with LOCK:   # the at-least-one check and the removal happen together
        q = question_or_404(c, body.get("id"))
        if len(c["questions"]) <= 1:
            raise HTTPException(400, "A client needs at least one question")
        c["questions"][:] = [x for x in c["questions"] if x["id"] != q["id"]]
        briefs = STATE["briefs"][c["id"]]
        dropped = sum(b["q"] == q["id"] for b in briefs)
        briefs[:] = [b for b in briefs if b["q"] != q["id"]]
    audit.log(c["id"], "Service", "strategist", "Question removed",
              q["text"] + (f" ({dropped} brief(s) removed with it)" if dropped else ""))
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
    past = STATE["scores"][client]
    trend = [past[w] for w in sorted(past) if w < week] + [share(probes)]
    delta = round(trend[-1] - trend[-2], 1) if len(trend) > 1 else 0
    unprobed = len({q["id"] for q in c["questions"]} - {p["q"] for p in probes})
    return {"week": week, "next_week": week + 1, "score": trend[-1], "delta": delta, "trend": trend,
            "columns": cols, "rows": rows, "aggregate": view != "question",
            "can_run": client not in STATE["running"], "samples": len(probes), "unprobed": unprobed,
            "runs": RUNS_PER_CELL, "by_run": run_spread(probes),
            "shipped": [s for s in STATE["shipped"][client] if s["week"] == week],
            "changes": STATE["changes"][client], "loop": loop_state(client)}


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


@app.post("/api/run/stream")
def run_stream(body: dict = Body(...)):
    """Run the next week's probe. One run per client at a time; a reset cancels its commit."""
    client = body.get("client")
    client_or_404(client)
    with LOCK:
        if client in STATE["running"]:
            raise HTTPException(409, "A probe run is already in progress for this client")
        STATE["running"].add(client)
        epoch, current = STATE["epoch"], STATE["week"][client]
        week, previous = current + 1, week_probes(client, current)

    def gen():
        try:
            final = {}
            for chunk in monitor_graph.stream({"client_id": client, "week": week, "previous": previous},
                                              stream_mode="updates"):
                for node, update in chunk.items():
                    final.update({k: v for k, v in update.items() if k != "answers"})
                    text = NODE_TEXT[node](update)
                    if STATE["epoch"] == epoch:
                        audit.log(client, "Agents", "monitoring graph", node, text)
                    yield sse({"node": node, "text": text})
                    time.sleep(0.35)  # pacing so the trace is readable on screen
            with LOCK:
                if STATE["epoch"] != epoch:   # the demo was reset while this run was in flight
                    yield sse({"done": True, "cancelled": True})
                    return
                STATE["scores"][client][current] = share(week_probes(client, current))   # freeze last week
                STATE["runs"][(client, week)] = final["probes"]
                STATE["week"][client] = week
                STATE["changes"][client] = final["changes"]
            yield sse({"done": True, "summary": final["summary"], "changes": final["changes"]})
        finally:
            if STATE["epoch"] == epoch:
                STATE["running"].discard(client)

    return StreamingResponse(gen(), media_type="text/event-stream")


def cell_probes(cid, q, engine, fresh=False):
    """The stored observations behind one grid cell.

    The engine is called again only when asked for a fresh re-probe, or when the stored rows are
    seeded history with no answer text yet; the result then replaces them, so the grid and the
    evidence always show the same thing.
    """
    week = STATE["week"][cid]
    run = STATE["runs"].setdefault((cid, week), [])
    have = [p for p in run if p["q"] == q and p["engine"] == engine]
    if not have:
        return week, []   # not probed yet: the next weekly run picks it up
    if fresh or any("text" not in p for p in have):
        new = monitor_graph.invoke({"client_id": cid, "week": week,
                                    "only": {"q": q, "engine": engine}}).get("probes") or []
        if new:
            with LOCK:
                run[:] = [p for p in run if not (p["q"] == q and p["engine"] == engine)] + new
            have = new
        elif fresh:
            have = []
    return week, have


@app.get("/api/cell")
def cell_detail(client: str, q: str, engine: str):
    c = client_or_404(client)
    question = question_or_404(c, q)
    engine_or_404(engine)
    _, probes = cell_probes(client, q, engine)
    brief = next((b for b in STATE["briefs"][client] if b["q"] == q and b["engine"] == engine), None)
    return {"question": question, "engine": ENGINE_NAMES[engine], "probes": probes, "brief": brief}


# ------------------------------------------------------------ 4. content action


@app.get("/api/briefs")
def briefs(client: str):
    client_or_404(client)
    return STATE["briefs"][client]


@app.post("/api/brief")
def brief(body: dict = Body(...)):
    cid, q, engine = body.get("client"), body.get("q"), body.get("engine")
    c = client_or_404(cid)
    question = question_or_404(c, q)
    engine_or_404(engine)
    week, probes = cell_probes(cid, q, engine)
    if not probes:
        raise HTTPException(409, "This question has not been probed yet; run the weekly probe first")
    label = f"{question['short']} on {ENGINE_NAMES[engine]}"
    trace, result = [], {}
    for chunk in content_graph.stream({"client_id": cid, "q": q, "engine": engine, "probes": probes},
                                      stream_mode="updates"):
        for node, update in chunk.items():
            trace.append(node)
            result.update(update)
            audit.log(cid, "Agents", "content graph", node, label,
                      model=update.get("drafted_by") if node == "draft_brief" else None)
    rec = {"id": db.next_id("b"), "client": cid, "q": q, "engine": engine, "status": "draft", "week": week,
           "question": question["short"], "engine_name": ENGINE_NAMES[engine],
           "created": time.strftime("%H:%M:%S"), "trace": trace, **result}
    with LOCK:
        STATE["briefs"][cid][:] = [b for b in STATE["briefs"][cid]
                                   if not (b["q"] == q and b["engine"] == engine and b["status"] != "verified")]
        STATE["briefs"][cid].insert(0, rec)
    return rec


def brief_or_404(cid, bid):
    client_or_404(cid)
    rec = next((b for b in STATE["briefs"][cid] if b["id"] == bid), None)
    if not rec:
        raise HTTPException(404, "Unknown brief")
    return rec


@app.post("/api/brief/approve")
def approve(body: dict = Body(...)):
    with LOCK:
        rec = brief_or_404(body.get("client"), body.get("id"))
        if rec["status"] != "draft":
            raise HTTPException(409, "Only a draft can be approved")
        rec.update(status="approved", approved_by=str(body.get("reviewer") or "MARS reviewer")[:80],
                   approved_at=time.strftime("%H:%M:%S"))
    audit.log(rec["client"], "Service", rec["approved_by"], "Brief approved",
              f"{rec['question']} on {rec['engine_name']}")
    return rec


@app.post("/api/ship")
def ship(body: dict = Body(...)):
    """Publish an approved brief and re-probe its cell; a published brief can be re-probed again.

    The brief is verified only when the fresh answers name the brand. Until then it stays
    "shipped": published, with the change not yet visible in the engine's answers.
    """
    with LOCK:
        rec = brief_or_404(body.get("client"), body.get("id"))
        if rec["status"] not in ("approved", "shipped"):
            raise HTTPException(409, "A reviewer must approve the brief before it ships")
        cid, q, engine = rec["client"], rec["q"], rec["engine"]
        if not any(x["id"] == q for x in CLIENTS[cid]["questions"]):
            raise HTTPException(409, "The question this brief targets has been removed")
        first = rec["status"] == "approved"
        if first:
            rec["status"] = "shipped"   # claimed here, so a second request cannot publish it again
    week = STATE["week"][cid]
    before = share(week_probes(cid, week))
    if first:
        rec["publish"] = publishing.publish(CLIENTS[cid], rec)
        rec["before"] = before
        audit.log(cid, "Connectors", "publishing", f"Publish ({rec['publish']['mode']})",
                  f"{len(rec['publish']['actions'])} placement(s) for {rec['question']}")
        engines.FIXES.add((cid, q, engine))   # simulated engines now answer with the brand named
    _, fresh = cell_probes(cid, q, engine, fresh=True)
    if not fresh:
        raise HTTPException(409, "The re-probe returned no answers; the brief stays published but unverified")
    after = share(week_probes(cid, week))
    result = cell(fresh)
    rec.update(after=after, reprobe=result, simulated=all(p["mode"] == "simulated" for p in fresh))
    if result["status"] == "named":
        rec["status"] = "verified"
        STATE["shipped"][cid].append({"question": rec["question"], "engine": rec["engine_name"],
                                      "before": rec["before"], "after": after, "week": week})
    audit.log(cid, "Agents", "monitoring graph", "Re-probe after content change",
              f"Named in {result['named']} of {result['total']} probes; share of answer {rec['before']}% to {after}%"
              + ("" if rec["status"] == "verified" else " (not yet verified)"))
    return rec


# ------------------------------------------------------------ 5 and 6. qualifying agent, fit and routing


@app.post("/api/chat")
def chat(body: dict = Body(...)):
    cid = body.get("client")
    c = client_or_404(cid)
    sid = body.get("session")
    if not isinstance(sid, str) or not SESSION_ID.match(sid):
        raise HTTPException(400, "Invalid session id")
    message = str(body.get("message") or "").strip()[:2000]
    if not message:
        raise HTTPException(400, "Empty message")
    key = (cid, sid)   # a conversation belongs to one client; the same id under another client is separate
    with LOCK:
        lock = _session_locks.setdefault(key, threading.Lock())
    with lock:   # one turn at a time per conversation, so a lead is routed and recorded once
        session = STATE["sessions"].setdefault(key, {"lead": {
            "source": "AI search referral", "question_asked": str(body.get("question_asked") or "")[:300],
            "engine": str(body.get("engine") or "Perplexity")[:40],
            "persona": str(body.get("persona") or "Operations lead")[:40],
            "trail": ["Search", "Research", "Search again"]}, "closed": False})
        if session["closed"]:
            return {"reply": "This conversation is closed. Start a new buyer to try again.", "outcome": "closed",
                    "lead": session["lead"], "fit": session["lead"].get("fit", {}), "trace": []}
        trace, result = [], {}
        for chunk in qualify_graph.stream({"client_id": cid, "message": message, "lead": session["lead"],
                                           "crm_id": STATE["crm"][cid]}, stream_mode="updates"):
            for node, update in chunk.items():
                trace.append(node)
                result.update(update)
                audit.log(cid, "Agents", "qualification graph", node, f"conversation {sid}",
                          model=update.get("extracted_by") if node == "extract" else None)
        session["lead"] = result["lead"]
        who = result["lead"].get("company") or result["lead"].get("vertical") or "buyer"
        if result["outcome"] in ("qualified", "screened_out"):
            session["closed"] = True
            STATE["leads"][cid].insert(0, {"id": sid, "outcome": result["outcome"], "lead": result["lead"],
                                           "crm": result.get("crm_result"), "at": time.strftime("%H:%M:%S")})
            if result["outcome"] == "qualified":
                audit.log(cid, "Connectors", "CRM adapter", f"Lead routed ({result['crm_result']['mode']})",
                          f"{who} to {result['crm_result']['crm']}")
            else:
                failed = ", ".join(k for k, v in result["fit"].items() if v is False)
                audit.log(cid, "Agents", "qualification graph", "Buyer screened out", f"{who}: failed {failed}")
        elif result["outcome"] == "delivery_failed":
            audit.log(cid, "Connectors", "CRM adapter", "Lead push failed",
                      f"{who} to {result['crm_result']['crm']}: {result['crm_result']['detail']}")
    return {"reply": result["reply"], "outcome": result["outcome"], "lead": result["lead"],
            "fit": result["fit"], "criteria": c["criteria"], "crm": result.get("crm_result"),
            "trace": trace, "extracted_by": result.get("extracted_by")}


@app.get("/api/leads")
def leads(client: str):
    client_or_404(client)
    return STATE["leads"][client]


@app.post("/api/crm/preview")
def crm_preview(body: dict = Body(...)):
    lead = body.get("lead") if isinstance(body.get("lead"), dict) else {}
    return {c["id"]: {"name": c["name"], "endpoint": "POST " + c["path"],
                      "payload": crm.build_payload(c["id"], lead)} for c in CRMS}


# ------------------------------------------------------------ 7. client onboarding


def _strings(value, limit=20):
    return [str(x).strip()[:300] for x in (value if isinstance(value, list) else []) if str(x).strip()][:limit]


@app.post("/api/clients")
def onboard(body: dict = Body(...)):
    name = str(body.get("name") or "").strip()[:80]
    texts = _strings(body.get("questions"), 50)
    if len(name) < 2 or not texts:
        raise HTTPException(400, "A client needs a name and at least one buyer question")
    cid = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "client"
    crm_id = body.get("crm") if body.get("crm") in CRM_IDS else CRMS[0]["id"]
    try:
        min_staff = max(0, int(body.get("min_staff") or 0))
    except (TypeError, ValueError):
        raise HTTPException(400, "Minimum staff must be a number")
    persona, stage = config.PERSONAS[0], config.STAGES[0]
    with LOCK:   # the name check and the creation happen together
        if cid in CLIENTS:
            raise HTTPException(409, "A client with this name already exists")
        CLIENTS[cid] = {
            "id": cid, "name": name, "tagline": str(body.get("tagline") or "Onboarded in this session")[:120],
            "domain": str(body.get("domain") or cid + ".example").strip().lower()[:120], "aliases": [name],
            "competitors": _strings(body.get("competitors")), "sources": list(config.DEFAULT_SOURCES),
            "proof_points": [x.rstrip(".") for x in _strings(body.get("proof_points"))],
            "questions": [{"id": f"q{i + 1}", "text": t, "short": t.rstrip("?")[:48].strip(),
                           "persona": persona, "stage": stage, "bias": 0.0} for i, t in enumerate(texts)],
            # An empty verticals or scopes list means no filter on that criterion.
            "criteria": {"min_staff": min_staff,
                         "verticals": [v for v in _strings(body.get("verticals")) if v in qualification.VERTICAL_WORDS],
                         "scopes": [v for v in _strings(body.get("scopes")) if v in qualification.SCOPE_WORDS]},
            "agent_opening": "Hi, thanks for stopping by. What are you trying to fix?", "crm": crm_id,
        }
        ensure(cid)
    audit.log(cid, "Service", "MARS delivery", "Client onboarded",
              f"{len(texts)} question(s), CRM {crm_id}, {len(ENGINES)} engines, {len(MARKETS)} markets")
    return {"id": cid}


@app.post("/api/settings")
def settings(body: dict = Body(...)):
    if "crm" in body or "criteria" in body:
        c = client_or_404(body.get("client"))
        if "crm" in body:
            if body["crm"] not in CRM_IDS:
                raise HTTPException(400, "Unsupported CRM")
            STATE["crm"][c["id"]] = body["crm"]
            audit.log(c["id"], "Service", "MARS delivery", "CRM connector changed", body["crm"])
        if "criteria" in body:
            try:
                min_staff = max(0, int((body["criteria"] or {}).get("min_staff")))
            except (TypeError, ValueError, AttributeError):
                raise HTTPException(400, "Minimum staff must be a number")
            c["criteria"]["min_staff"] = min_staff
            audit.log(c["id"], "Service", "MARS delivery", "Fit criteria changed", f"min_staff {min_staff}")
    if "agent_model" in body:
        if body["agent_model"] not in {m["id"] for m in AGENT_MODELS}:
            raise HTTPException(400, "Unsupported agent model")
        gateway.set_agent_model(body["agent_model"])
    return {"agent": gateway.agent_status(refresh=True), "routes": gateway.routes(), "crm": STATE["crm"]}


# ------------------------------------------------------------ 8. reporting and audit


@app.get("/api/report")
def report(client: str):
    c = client_or_404(client)
    week = STATE["week"][client]
    probes = week_probes(client, week)
    prev = STATE["scores"][client].get(week - 1)
    qmeta = {q["id"]: q for q in c["questions"]}
    cells = {}
    for p in probes:
        cells.setdefault((p["q"], p["engine"]), []).append(p)
    near = [{"question": qmeta[q]["short"], "engine": ENGINE_NAMES[e]}
            for (q, e), items in cells.items() if cell(items)["status"] == "cited"]
    # Live coverage is what the stored answers say, not which keys are configured: a keyed engine
    # whose call failed falls back to a simulated answer and is counted as simulated.
    live_probes = sum(p.get("mode") == "live" for p in probes)
    live_engines = len({p["engine"] for p in probes if p.get("mode") == "live"})
    return {
        "client": c["name"], "week": week, "score": share(probes),
        "delta": round(share(probes) - prev, 1) if prev is not None else 0,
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
        "method": (f"{len(cells)} question and engine pairs x {len(MARKETS)} markets x {RUNS_PER_CELL} runs. "
                   f"A loss is flagged when a cell's named rate falls by more than "
                   f"{round(100 * LOSS_THRESHOLD)} points. {live_probes} of {len(probes)} answers came from "
                   f"live engine calls ({live_engines} of {len(ENGINES)} engines); the rest are simulated."),
    }


@app.get("/api/audit")
def audit_log(client: str):
    client_or_404(client)
    return audit.recent(client)


@app.post("/api/reset")
def reset():
    reset_state()
    return {"ok": True}
