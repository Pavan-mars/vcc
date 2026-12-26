"""Service layer: the API the console calls.

It loads client configuration, runs the agent graphs, records results in the store and
writes an audit event for every step. Modules, in the order of the delivery strategy:
question workspace, probe and monitoring, share-of-answer dashboard, content action,
qualifying agent, fit and routing, client onboarding, reporting and audit.

Every API route needs a signed-in user (see auth.py for the roles). Requests from other
origins are refused, and anything that launches probes or changes state is a POST. The
store is saved to durable storage after each change.
"""
import json
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

from .. import config
from ..agents import content, discovery, monitoring, qualification
from ..config import (AGENT_MODELS, BASELINE_WEEK, CLIENTS, CRMS, DEFAULT_DEAL, ENGINES, LOSS_THRESHOLD, MARKETS,
                      PILLARS, ROOT, RUNS_PER_CELL)
from ..connectors import crm, engines, publishing
from ..models import gateway
from ..store import audit, db, persist, snapshot
from ..store.db import STATE
from . import auth, insights, report_page

app = FastAPI(title="AEO delivery platform prototype", docs_url=None, redoc_url=None, openapi_url=None)
FRONTEND = ROOT / "frontend" / "index.html"
DOCS = ROOT / "docs"   # pitch deck and strategy document, served to signed-in staff only

monitor_graph = monitoring.build_graph()
content_graph = content.build_graph()
qualify_graph = qualification.build_graph()
discovery_graph = discovery.build_graph()

ENGINE_NAMES = {e["id"]: e["name"] for e in ENGINES}
CRM_IDS = {c["id"] for c in CRMS}
SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
USERNAME = re.compile(r"^[A-Za-z0-9._-]{3,40}$")
STATUS_LABEL = {"draft": "draft, awaiting approval", "approved": "approved, ready to publish",
                "shipped": "published, not yet verified", "verified": "published and confirmed by re-probe"}

LOCK = threading.RLock()          # guards check-then-change sequences on shared state
_session_locks = {}               # one lock per buyer conversation, so a turn is processed once

OPEN_PATHS = {"/api/login", "/api/session", "/api/logout", "/api/public/chat"}
ADMIN_PATHS = ("/api/users", "/api/reset")
STAFF_PATHS = ("/api/audit", "/api/discover")   # internal working detail, not for client accounts


def save_state():
    with LOCK:
        snapshot.save()


@app.middleware("http")
async def guard(request: Request, call_next):
    """Same-origin check, sign-in, role limits, and a save after every change."""
    path = request.url.path
    is_api = path.startswith("/api/")
    if path == "/report":
        with LOCK:
            snapshot.sync()
    if is_api:
        origin = request.headers.get("origin")
        site = request.headers.get("sec-fetch-site")
        if (origin and urlsplit(origin).netloc != request.headers.get("host")) or \
                site not in (None, "same-origin", "none"):
            return JSONResponse({"detail": "Cross-origin requests are not accepted"}, status_code=403)
        with LOCK:
            snapshot.sync()   # pick up changes written by another process on the same database
    user = auth.user_for(request.cookies.get(auth.COOKIE, ""))
    request.state.user = user
    if is_api and path not in OPEN_PATHS:
        if not user:
            return JSONResponse({"detail": "Sign in to continue"}, status_code=401)
        if path.startswith(ADMIN_PATHS) and user["role"] != "admin":
            return JSONResponse({"detail": "Only an administrator can do this"}, status_code=403)
        if user["role"] == "client":
            if request.method != "GET":
                return JSONResponse({"detail": "Client accounts are read-only"}, status_code=403)
            if path.startswith(STAFF_PATHS):
                return JSONResponse({"detail": "Not available to client accounts"}, status_code=403)
            asked = request.query_params.get("client")
            if asked and asked != user.get("client"):
                return JSONResponse({"detail": "This account cannot see that client"}, status_code=403)
    response = await call_next(request)
    # Saved whatever the status: a handler can change state and then refuse the rest of the request.
    if is_api and request.method == "POST" and path != "/api/run/stream":
        save_state()
    return response


def who(request):
    return request.state.user["name"]


def share(probes):
    return round(100 * sum(p["status"] == "named" for p in probes) / max(len(probes), 1), 1)


def seeded_probes(cid, week, with_text=False):
    """Illustrative history for a client's starting questions. Past weeks need only the statuses;
    the baseline week carries full simulated answers so sources and competitors can be read from it."""
    client = CLIENTS[cid]
    out = []
    for q in client["questions"]:
        for e in ENGINES:
            for m in MARKETS:
                for r in range(RUNS_PER_CELL):
                    row = {"q": q["id"], "engine": e["id"], "market": m, "run": r}
                    if with_text:
                        answer = engines._sim_answer(client, q, e["id"], m, week, r)
                        row.update(answer)
                        row.update(engines.classify(cid, answer))
                    else:
                        row["status"] = engines._sim_status(client, q, e["id"], m, week, r)
                    out.append(row)
    return out


def ensure(cid):
    """Give a client its store entries. A simulated client starts with seeded history; a real
    brand (live_only) starts empty, because nothing has been measured for it yet."""
    db.ensure_client(cid)
    if (cid, BASELINE_WEEK) in STATE["runs"]:
        return
    if CLIENTS[cid].get("live_only"):
        STATE["runs"][(cid, BASELINE_WEEK)] = []
        return
    STATE["scores"][cid].update({w: share(seeded_probes(cid, w)) for w in range(1, BASELINE_WEEK)})
    STATE["runs"][(cid, BASELINE_WEEK)] = seeded_probes(cid, BASELINE_WEEK, with_text=True)


def reset_state():
    with LOCK:
        config.reset_clients()
        engines.FIXES.clear()
        audit.reset()
        db.reset()
        _session_locks.clear()
        STATE["running"].clear()
        for cid in CLIENTS:
            ensure(cid)


def start():
    """Load the saved store, or seed a fresh one, and make sure an administrator exists."""
    with LOCK:
        if snapshot.load():
            for cid in CLIENTS:
                ensure(cid)
        else:
            reset_state()
        auth.seed_admin()
        snapshot.save()


start()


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


def visible_clients(user):
    return [c for c in list(CLIENTS.values()) if user["role"] != "client" or c["id"] == user.get("client")]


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


def trend_of(cid):
    week = STATE["week"][cid]
    past = STATE["scores"][cid]
    now = week_probes(cid, week)
    return [past[w] for w in sorted(past) if w < week] + ([share(now)] if now else [])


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


def conversations(cid):
    return sum(1 for (c, _s) in STATE["sessions"] if c == cid)


# ------------------------------------------------------------ pages


@app.get("/")
def index():
    return FileResponse(FRONTEND)


def _staff_file(request, name, media_type=None):
    user = request.state.user
    if not user or user["role"] == "client":
        return RedirectResponse("/")
    return FileResponse(DOCS / name, media_type=media_type)


@app.get("/deck.html")
def deck(request: Request):
    return _staff_file(request, "deck.html")


@app.get("/strategy.pdf")
def strategy(request: Request):
    return _staff_file(request, "strategy.pdf", "application/pdf")


# ------------------------------------------------------------ sign-in and users


def _cookie(response, request, token, max_age):
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(auth.COOKIE, token, max_age=max_age, httponly=True, samesite="lax", secure=secure, path="/")


@app.post("/api/login")
def login(request: Request, body: dict = Body(...)):
    username = str(body.get("username") or "").strip()
    if not auth.configured():
        raise HTTPException(503, "Sign-in is not set up on this server. Set AEO_ADMIN_PASSWORD and redeploy.")
    caller = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "")).split(",")[0].strip()
    if auth.locked_out(username, caller):
        raise HTTPException(429, "Too many failed attempts from this address. Wait five minutes and try again.")
    user = auth.check(username, str(body.get("password") or ""), caller)
    if not user:
        raise HTTPException(401, "The username or password is not right")
    audit.log(user.get("client"), "Service", user["name"], "Signed in", user["role"])
    response = JSONResponse({"user": auth.public(user)})
    _cookie(response, request, auth.issue(username), auth.SESSION_SECONDS)
    return response


@app.post("/api/logout")
def logout(request: Request):
    response = JSONResponse({"ok": True})
    _cookie(response, request, "", 0)
    return response


@app.get("/api/session")
def session(request: Request):
    user = request.state.user
    return {"user": auth.public(user) if user else None, "configured": auth.configured()}


@app.get("/api/users")
def users():
    return [auth.public(u) for u in snapshot.USERS.values()]


@app.post("/api/users")
def add_user(request: Request, body: dict = Body(...)):
    username, password = str(body.get("username") or "").strip(), str(body.get("password") or "")
    role, client = body.get("role"), body.get("client") or None
    if not USERNAME.match(username):
        raise HTTPException(400, "A username is 3 to 40 letters, digits, dots, dashes or underscores")
    if len(password) < 10:
        raise HTTPException(400, "A password needs at least 10 characters")
    if role not in auth.ROLES:
        raise HTTPException(400, "Unknown role")
    if role == "client" and client not in CLIENTS:
        raise HTTPException(400, "A client account must be tied to a client")
    with LOCK:
        if username in snapshot.USERS:
            raise HTTPException(409, "That username is taken")
        made = auth.set_user(username, password, role, name=str(body.get("name") or username)[:60],
                             client=client if role == "client" else None)
    audit.log(None, "Service", who(request), "User added", f"{username} ({role})")
    return made


@app.post("/api/users/delete")
def delete_user(request: Request, body: dict = Body(...)):
    username = body.get("username")
    with LOCK:
        if username not in snapshot.USERS:
            raise HTTPException(404, "Unknown user")
        if username == request.state.user["username"]:
            raise HTTPException(400, "You cannot remove the account you are signed in with")
        del snapshot.USERS[username]
    audit.log(None, "Service", who(request), "User removed", str(username))
    return {"ok": True}


# ------------------------------------------------------------ bootstrap


@app.get("/api/bootstrap")
def bootstrap(request: Request):
    user = request.state.user
    live = engines.live_engines()
    models = list(AGENT_MODELS)
    agent = gateway.agent_status(refresh=True)
    if agent["model"] not in {m["id"] for m in models}:   # a hosted model chosen in the environment
        models.insert(0, {"id": agent["model"], "family": "Configured", "vendor": "AGENT_LLM_MODEL",
                          "licence": "as provided", "use": "Model set in the environment"})
    staff = user["role"] != "client"
    return {
        "user": auth.public(user),
        "clients": [{"id": c["id"], "name": c["name"], "tagline": c["tagline"], "criteria": c["criteria"],
                     "crm": STATE["crm"][c["id"]], "opening": c["agent_opening"],
                     "live_only": bool(c.get("live_only")), "competitors": c["competitors"],
                     "deal": {**DEFAULT_DEAL, **(c.get("deal") or {})},
                     "sample_question": next((q["text"] for q in c["questions"] if q["stage"] == "Search again"),
                                             c["questions"][0]["text"])}
                    for c in visible_clients(user)],
        "engines": engines.engine_catalogue(), "markets": MARKETS,
        # Client accounts get no detail of how the platform is hosted or wired.
        "agent_models": models if staff else [], "routes": gateway.routes() if staff else [],
        "agent": agent if staff else {"live": agent["live"], "model": "", "base_url": "", "reachable": None},
        "crms": CRMS, "crm_status": crm.status() if staff else {}, "personas": config.PERSONAS, "stages": config.STAGES,
        "verticals": list(qualification.VERTICAL_WORDS), "scopes": list(qualification.SCOPE_WORDS),
        "pillars": PILLARS, "brand": STATE["brand"],
        "storage": {"backend": persist.backend(), "location": persist.location(),
                    "durable": persist.durable(), "enabled": persist.enabled()} if staff else None,
        "live": {"engines": [e["name"] for e in live], "runs": RUNS_PER_CELL, "markets": len(MARKETS)},
    }


# ------------------------------------------------------------ portfolio


def overview(cid):
    c = CLIENTS[cid]
    week = STATE["week"][cid]
    probes = week_probes(cid, week)
    trend = trend_of(cid)
    briefs = STATE["briefs"][cid]
    leads = STATE["leads"][cid]
    pipe = insights.pipeline(c, leads, conversations(cid))
    return {"id": cid, "name": c["name"], "week": week, "score": trend[-1] if trend else None, "probed": bool(probes),
            "delta": round(trend[-1] - trend[-2], 1) if len(trend) > 1 else 0,
            "losses": len(STATE["changes"][cid]),
            "open_briefs": sum(b["status"] in ("draft", "approved", "shipped") for b in briefs),
            "verified": sum(b["status"] == "verified" for b in briefs),
            "qualified": pipe["qualified"], "pipeline_value": pipe["pipeline_value"],
            "scorecard": insights.pillars(c, probes, briefs)["overall"],
            "real_brand": bool(c.get("live_only")), "running": cid in STATE["running"]}



@app.get("/api/portfolio")
def portfolio(request: Request):
    rows = [overview(c["id"]) for c in visible_clients(request.state.user)]
    # The client that lost most this week comes first; clients with nothing measured yet go last.
    rows.sort(key=lambda r: (not r["probed"], r["delta"], -r["losses"]))
    return {"clients": rows,
            "totals": {"clients": len(rows), "losses": sum(r["losses"] for r in rows),
                       "open_briefs": sum(r["open_briefs"] for r in rows),
                       "qualified": sum(r["qualified"] for r in rows),
                       "pipeline_value": sum(r["pipeline_value"] for r in rows)}}


# ------------------------------------------------------------ 1. question workspace


@app.get("/api/questions")
def questions(client: str):
    c = client_or_404(client)
    probed = {p["q"] for p in week_probes(client, STATE["week"][client])}
    return [{**q, "probed": q["id"] in probed} for q in c["questions"]]


def _new_question(c, text, persona=None, stage=None, short=None):
    STATE["qseq"][c["id"]] += 1   # ids are never reused, so a new question cannot inherit old answers
    q = {"id": f"q{STATE['qseq'][c['id']]}", "text": text[:300],
         "short": str(short or text.rstrip("?"))[:48].strip(),
         "persona": persona if persona in config.PERSONAS else config.PERSONAS[0],
         "stage": stage if stage in config.STAGES else config.STAGES[0], "bias": 0.0}
    c["questions"].append(q)
    return q


@app.post("/api/questions")
def add_question(request: Request, body: dict = Body(...)):
    c = client_or_404(body.get("client"))
    text = str(body.get("text") or "").strip()
    if len(text) < 8:
        raise HTTPException(400, "Enter the buyer question in full")
    with LOCK:
        q = _new_question(c, text, body.get("persona"), body.get("stage"), body.get("short"))
    audit.log(c["id"], "Service", who(request), "Question added", q["text"])
    return q


@app.post("/api/questions/delete")
def delete_question(request: Request, body: dict = Body(...)):
    c = client_or_404(body.get("client"))
    with LOCK:   # the at-least-one check and the removal happen together
        q = question_or_404(c, body.get("id"))
        if len(c["questions"]) <= 1:
            raise HTTPException(400, "A client needs at least one question")
        c["questions"][:] = [x for x in c["questions"] if x["id"] != q["id"]]
        briefs = STATE["briefs"][c["id"]]
        dropped = sum(b["q"] == q["id"] for b in briefs)
        briefs[:] = [b for b in briefs if b["q"] != q["id"]]
    audit.log(c["id"], "Service", who(request), "Question removed",
              q["text"] + (f" ({dropped} brief(s) removed with it)" if dropped else ""))
    return {"ok": True}


@app.get("/api/discover")
def discovered(client: str):
    client_or_404(client)
    return STATE["discovery"][client] or {"candidates": [], "generated": 0}


@app.post("/api/discover")
def discover(request: Request, body: dict = Body(...)):
    """Run the question-discovery agent: up to 200 candidates and a proposed priority set."""
    c = client_or_404(body.get("client"))
    trace, result = [], {}
    for chunk in discovery_graph.stream({"client_id": c["id"]}, stream_mode="updates"):
        for node, update in chunk.items():
            trace.append(node)
            result.update(update)
            audit.log(c["id"], "Agents", "discovery graph", node, f"{len(result.get('candidates') or [])} candidate(s)",
                      model=update.get("generated_by") if node == "generate_candidates" else None)
    out = {"candidates": result["candidates"], "generated": len(result["candidates"]),
           "raw": result["raw_count"], "proposed": result["proposed"], "generated_by": result["generated_by"],
           "trace": trace, "by": who(request), "at": time.strftime("%d %b %H:%M")}
    STATE["discovery"][c["id"]] = out
    return out


@app.post("/api/discover/accept")
def accept_discovered(request: Request, body: dict = Body(...)):
    c = client_or_404(body.get("client"))
    found = STATE["discovery"][c["id"]]
    raw_ids = body.get("ids")
    ids = {i for i in (raw_ids if isinstance(raw_ids, list) else []) if isinstance(i, str)}
    if not found or not ids:
        raise HTTPException(400, "Select at least one discovered question")
    added = []
    with LOCK:
        have = {q["text"].lower() for q in c["questions"]}
        for cand in found["candidates"]:
            if cand["id"] in ids and cand["text"].lower() not in have:
                added.append(_new_question(c, cand["text"], cand["persona"], cand["stage"]))
                have.add(cand["text"].lower())
        found["candidates"] = [x for x in found["candidates"] if x["id"] not in ids]
        found["generated"] = len(found["candidates"])   # the summary counts what is still on offer
        found["proposed"] = sum(x["priority"] for x in found["candidates"])
        found["added"] = found.get("added", 0) + len(added)
    audit.log(c["id"], "Service", who(request), "Discovered questions added", f"{len(added)} question(s)")
    return {"added": len(added), "questions": len(c["questions"])}


# ------------------------------------------------------------ 2 and 3. monitoring and dashboard


@app.get("/api/soa")
def soa(client: str, view: str = "question"):
    c = client_or_404(client)
    week = STATE["week"][client]
    probes = week_probes(client, week)
    qmeta = {q["id"]: q for q in c["questions"]}
    probed_engines = [e["id"] for e in engines.engines_for(c)]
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
    trend = trend_of(client)
    delta = round(trend[-1] - trend[-2], 1) if len(trend) > 1 else 0
    unprobed = len({q["id"] for q in c["questions"]} - {p["q"] for p in probes})
    return {"week": week, "next_week": week + 1, "score": trend[-1] if trend else None, "delta": delta, "trend": trend,
            "measured": bool(probes), "first_measurement": bool(probes) and len(trend) < 2,
            "columns": cols, "rows": rows, "aggregate": view != "question",
            "can_run": client not in STATE["running"], "samples": len(probes), "unprobed": unprobed,
            "runs": RUNS_PER_CELL, "by_run": run_spread(probes),
            "real_brand": bool(c.get("live_only")), "probed_engines": probed_engines,
            "live_answers": sum(p.get("mode") == "live" for p in probes),
            "planned_calls": len(c["questions"]) * len(probed_engines) * len(MARKETS) * RUNS_PER_CELL,
            "shipped": [s for s in STATE["shipped"][client] if s["week"] == week],
            "changes": STATE["changes"][client], "loop": loop_state(client)}


def sse(event):
    return "data: " + json.dumps(event) + "\n\n"


def _probe_text(u):
    answers, failed = u.get("answers") or [], u.get("failed") or []
    eid = (answers or failed)[0]["engine"]
    text = f"Probed {ENGINE_NAMES[eid]}: {len(answers)} answers"
    if answers:
        text += f" ({answers[0]['mode']})"
    fell = sum(bool(a.get("fallback")) for a in answers)
    if fell:
        text += f"; {fell} live call(s) failed and were replaced by simulated answers"
    if failed:
        text += f"; {len(failed)} call(s) returned no answer ({failed[0]['error'][:80]})"
    return text


NODE_TEXT = {
    "plan_probes": lambda u: f"Planned {len(u['plan'])} probes (questions x engines x markets x {RUNS_PER_CELL} runs)",
    "probe_engine": _probe_text,
    "classify_answers": lambda u: f"Classified {len(u['probes'])} answers as named, cited or absent",
    "score": lambda u: f"Share of answer {u['summary']['share_of_answer']}% "
                       f"({u['summary']['named']} named of {u['summary']['probes']})",
    "detect_changes": lambda u: (f"{len(u['changes'])} question(s) lost ground: "
                                 + "; ".join(f"{c['question']} on {ENGINE_NAMES[c['engine']]}" for c in u['changes'])
                                 if u["changes"] else "No losses against last week")
                                + f". {u['noise_cells']} cell(s) moved within run-to-run noise and were not flagged",
}


@app.post("/api/run/stream")
def run_stream(request: Request, body: dict = Body(...)):
    """Run the next week's probe. One run per client at a time; a reset cancels its commit."""
    client = body.get("client")
    c = client_or_404(client)
    actor = who(request)
    if c.get("live_only") and not engines.live_engines():
        raise HTTPException(409, "No engine API key is set, so a real brand cannot be probed. "
                                 "Set a key and restart, or onboard the client with simulated answers.")
    with LOCK:
        if client in STATE["running"]:
            raise HTTPException(409, "A probe run is already in progress for this client")
        token = STATE["running"][client] = object()   # identifies this run, so only it clears the flag
        epoch, current = STATE["epoch"], STATE["week"][client]
        week, previous = current + 1, week_probes(client, current)

    def gen():
        try:
            final = {}
            audit.log(client, "Service", actor, "Weekly probe started", f"week {week}")
            for chunk in monitor_graph.stream({"client_id": client, "week": week, "previous": previous},
                                              stream_mode="updates"):
                for node, update in chunk.items():
                    final.update({k: v for k, v in update.items() if k not in ("answers", "failed")})
                    text = NODE_TEXT[node](update)
                    if STATE["epoch"] == epoch:
                        audit.log(client, "Agents", "monitoring graph", node, text)
                    yield sse({"node": node, "text": text})
                    time.sleep(0.35)  # pacing so the trace is readable on screen
            # The outcome is decided under the lock and reported after it is released: a generator
            # that yields while holding the lock would keep it for as long as the reader is slow.
            with LOCK:
                if STATE["epoch"] != epoch or client not in CLIENTS:   # reset while this run was in flight
                    outcome = {"done": True, "cancelled": True}
                elif not final["probes"]:   # a real brand whose every call failed: nothing was measured
                    outcome = {"done": True, "error": "No engine returned an answer, so the week was not recorded."}
                else:
                    if previous:   # freeze last week's score; an unmeasured week leaves no point on the trend
                        STATE["scores"][client][current] = share(previous)
                    STATE["runs"][(client, week)] = final["probes"]
                    STATE["week"][client] = week
                    STATE["changes"][client] = final["changes"]
                    outcome = {"done": True, "summary": final["summary"], "changes": final["changes"]}
            yield sse(outcome)
        finally:
            with LOCK:
                if STATE["running"].get(client) is token:
                    del STATE["running"][client]
            save_state()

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
            save_state()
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


@app.get("/api/competitors")
def competitors(client: str):
    c = client_or_404(client)
    return insights.competitor_share(c, week_probes(client, STATE["week"][client]))


@app.get("/api/sources")
def sources(client: str):
    c = client_or_404(client)
    return insights.source_map(c, week_probes(client, STATE["week"][client]))


@app.get("/api/pillars")
def pillars(client: str):
    c = client_or_404(client)
    return insights.pillars(c, week_probes(client, STATE["week"][client]), STATE["briefs"][client])


# ------------------------------------------------------------ 4. content action


@app.get("/api/briefs")
def briefs(client: str):
    client_or_404(client)
    return STATE["briefs"][client]


@app.post("/api/brief")
def brief(request: Request, body: dict = Body(...)):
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
           "question": question["short"], "engine_name": ENGINE_NAMES[engine], "requested_by": who(request),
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
def approve(request: Request, body: dict = Body(...)):
    """The signed-in user is the reviewer of record."""
    with LOCK:
        rec = brief_or_404(body.get("client"), body.get("id"))
        if rec["status"] != "draft":
            raise HTTPException(409, "Only a draft can be approved")
        rec.update(status="approved", approved_by=who(request), approved_at=time.strftime("%H:%M:%S"))
    audit.log(rec["client"], "Service", rec["approved_by"], "Brief approved",
              f"{rec['question']} on {rec['engine_name']}")
    return rec


@app.post("/api/ship")
def ship(request: Request, body: dict = Body(...)):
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
                  f"{len(rec['publish']['actions'])} placement(s) for {rec['question']}, by {who(request)}")
        if not CLIENTS[cid].get("live_only"):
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


def widget_key(cid):
    """The key a client's public chat page carries: derived from the server secret, so it survives a reset."""
    return auth.sign("widget:" + cid)[:24]


_public_hits = {}   # caller address -> times of recent public chat messages


@app.get("/api/widget")
def widget_link(client: str):
    client_or_404(client)
    return {"url": f"/widget?client={client}&key={widget_key(client)}"}


@app.get("/widget")
def widget_page(client: str, key: str):
    """The buyer chat on its own page, with no sign-in, for embedding on the client's site."""
    if client not in CLIENTS or not auth.same(key, widget_key(client)):
        raise HTTPException(404, "Not found")
    return HTMLResponse(report_page.widget(CLIENTS[client], key))


@app.post("/api/public/chat")
def public_chat(request: Request, body: dict = Body(...)):
    """The same qualifying agent for a buyer who is not signed in. It needs the client's chat key,
    is limited per caller address, and returns only the reply and the outcome."""
    cid = body.get("client")
    if cid not in CLIENTS or not auth.same(str(body.get("key") or ""), widget_key(cid)):
        raise HTTPException(404, "Not found")
    caller = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "")).split(",")[0].strip()
    now = time.time()
    for k in [k for k, v in _public_hits.items() if now - v[-1] > 600]:
        del _public_hits[k]
    hits = [t for t in _public_hits.get(caller, []) if now - t < 600]
    if len(hits) >= 40 or len(_public_hits) > 20_000:
        raise HTTPException(429, "Too many messages. Please try again in a few minutes.")
    _public_hits[caller] = hits + [now]
    sid = body.get("session")
    out = chat({**body, "session": "w-" + sid if isinstance(sid, str) else None, "engine": "Website chat",
                "question_asked": "", "persona": "Website visitor"})
    return {"reply": out["reply"], "outcome": out["outcome"] if out["outcome"] != "delivery_failed" else "asking"}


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
        who_ = result["lead"].get("company") or result["lead"].get("vertical") or "buyer"
        if result["outcome"] in ("qualified", "screened_out"):
            session["closed"] = True
            STATE["leads"][cid].insert(0, {"id": sid, "outcome": result["outcome"], "lead": result["lead"],
                                           "crm": result.get("crm_result"), "at": time.strftime("%H:%M:%S")})
            if result["outcome"] == "qualified":
                audit.log(cid, "Connectors", "CRM adapter", f"Lead routed ({result['crm_result']['mode']})",
                          f"{who_} to {result['crm_result']['crm']}")
            else:
                failed = ", ".join(k for k, v in result["fit"].items() if v is False)
                audit.log(cid, "Agents", "qualification graph", "Buyer screened out", f"{who_}: failed {failed}")
        elif result["outcome"] == "delivery_failed":
            audit.log(cid, "Connectors", "CRM adapter", "Lead push failed",
                      f"{who_} to {result['crm_result']['crm']}: {result['crm_result']['detail']}")
    return {"reply": result["reply"], "outcome": result["outcome"], "lead": result["lead"],
            "fit": result["fit"], "criteria": c["criteria"], "crm": result.get("crm_result"),
            "trace": trace, "extracted_by": result.get("extracted_by"), "replied_by": result.get("replied_by")}


@app.get("/api/leads")
def leads(client: str):
    client_or_404(client)
    return STATE["leads"][client]


@app.get("/api/pipeline")
def pipeline(client: str):
    c = client_or_404(client)
    return insights.pipeline(c, STATE["leads"][client], conversations(client))


@app.post("/api/crm/preview")
def crm_preview(body: dict = Body(...)):
    lead = body.get("lead") if isinstance(body.get("lead"), dict) else {}
    return {c["id"]: {"name": c["name"], "endpoint": "POST " + c["path"],
                      "payload": crm.build_payload(c["id"], lead)} for c in CRMS}


# ------------------------------------------------------------ 7. client onboarding


def _strings(value, limit=20):
    return [str(x).strip()[:300] for x in (value if isinstance(value, list) else []) if str(x).strip()][:limit]


def _deal(raw, base=None):
    """Deal assumptions from a form: an average value in dollars and a close rate as a percentage (0 to 100)."""
    out = dict(base or DEFAULT_DEAL)
    raw = raw if isinstance(raw, dict) else {}
    try:
        if raw.get("avg_value") not in (None, ""):
            out["avg_value"] = max(0, int(float(raw["avg_value"])))
        if raw.get("close_rate") not in (None, ""):
            out["close_rate"] = round(min(max(float(raw["close_rate"]), 0), 100) / 100, 4)
    except (TypeError, ValueError):
        raise HTTPException(400, "Deal value and close rate must be numbers")
    return out


@app.post("/api/clients")
def onboard(request: Request, body: dict = Body(...)):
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
    live_only = bool(body.get("live_only"))
    domain = re.sub(r"^[a-z]+://", "", str(body.get("domain") or "").strip().lower()).split("/")[0][:120]
    if live_only and "." not in domain:
        raise HTTPException(400, "A real brand needs its website domain, so citations of its site can be recognised")
    persona, stage = config.PERSONAS[0], config.STAGES[0]
    with LOCK:   # the name check and the creation happen together
        if cid in CLIENTS:
            raise HTTPException(409, "A client with this name already exists")
        CLIENTS[cid] = {
            "id": cid, "name": name, "tagline": str(body.get("tagline") or (
                "Real brand: live engine answers only" if live_only else "Onboarded in the console; simulated answers"))[:120],
            "domain": domain or cid + ".example", "aliases": [name] + _strings(body.get("aliases"), 5),
            "competitors": _strings(body.get("competitors")),
            "sources": [] if live_only else list(config.DEFAULT_SOURCES),
            "proof_points": [x.rstrip(".") for x in _strings(body.get("proof_points"))],
            "questions": [{"id": f"q{i + 1}", "text": t, "short": t.rstrip("?")[:48].strip(),
                           "persona": persona, "stage": stage, "bias": 0.0} for i, t in enumerate(texts)],
            # An empty verticals or scopes list means no filter on that criterion.
            "criteria": {"min_staff": min_staff,
                         "verticals": [v for v in _strings(body.get("verticals")) if v in qualification.VERTICAL_WORDS],
                         "scopes": [v for v in _strings(body.get("scopes")) if v in qualification.SCOPE_WORDS]},
            "agent_opening": "Hi, thanks for stopping by. What are you trying to fix?", "crm": crm_id,
            "live_only": live_only, "deal": _deal(body.get("deal")),
        }
        ensure(cid)
    audit.log(cid, "Service", who(request), "Client onboarded",
              f"{len(texts)} question(s), CRM {crm_id}, " + ("real brand, live engines only" if live_only
                                                              else f"{len(ENGINES)} engines, simulated answers"))
    return {"id": cid}


@app.post("/api/settings")
def settings(request: Request, body: dict = Body(...)):
    if any(k in body for k in ("crm", "criteria", "deal")):
        c = client_or_404(body.get("client"))
        if "crm" in body:
            if body["crm"] not in CRM_IDS:
                raise HTTPException(400, "Unsupported CRM")
            STATE["crm"][c["id"]] = body["crm"]
            audit.log(c["id"], "Service", who(request), "CRM connector changed", body["crm"])
        if "criteria" in body:
            try:
                min_staff = max(0, int((body["criteria"] or {}).get("min_staff")))
            except (TypeError, ValueError, AttributeError):
                raise HTTPException(400, "Minimum staff must be a number")
            c["criteria"]["min_staff"] = min_staff
            audit.log(c["id"], "Service", who(request), "Fit criteria changed", f"min_staff {min_staff}")
        if "deal" in body:
            c["deal"] = _deal(body["deal"], {**DEFAULT_DEAL, **(c.get("deal") or {})})
            audit.log(c["id"], "Service", who(request), "Deal assumptions changed",
                      f"average ${c['deal']['avg_value']:,}, close rate {round(100 * c['deal']['close_rate'])}%")
    if "brand" in body:
        raw = body["brand"] if isinstance(body["brand"], dict) else {}
        agency = str(raw.get("agency") or "").strip()[:60]
        accent = str(raw.get("accent") or "").strip()
        if not agency:
            raise HTTPException(400, "The agency name cannot be empty")
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", accent):
            raise HTTPException(400, "The accent colour is a six-digit hex value such as #4338ca")
        STATE["brand"] = {"agency": agency, "accent": accent, "footer": str(raw.get("footer") or "").strip()[:100]}
        audit.log(None, "Service", who(request), "Report branding changed", agency)
    if "agent_model" in body:
        if body["agent_model"] not in {m["id"] for m in AGENT_MODELS} | {gateway.agent_status()["model"]}:
            raise HTTPException(400, "Unsupported agent model")
        gateway.set_agent_model(body["agent_model"])
    return {"agent": gateway.agent_status(refresh=True), "routes": gateway.routes(), "crm": STATE["crm"],
            "brand": STATE["brand"]}


# ------------------------------------------------------------ 8. reporting and audit


def build_report(client):
    c = CLIENTS[client]
    week = STATE["week"][client]
    probes = week_probes(client, week)
    prev = STATE["scores"][client].get(week - 1)
    trend = trend_of(client)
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
    probed_engines = [e for e in ENGINES if any(p["engine"] == e["id"] for p in probes)]
    return {
        "client": c["name"], "week": week, "score": share(probes), "trend": trend,
        "measured": bool(probes), "first_measurement": bool(probes) and len(trend) < 2,
        "delta": round(share(probes) - prev, 1) if prev is not None else 0,
        "probes": len(probes), "named": sum(p["status"] == "named" for p in probes),
        "cited": sum(p["status"] == "cited" for p in probes),
        "absent": sum(p["status"] == "absent" for p in probes),
        "by_engine": [{"name": e["name"], "pct": cell([p for p in probes if p["engine"] == e["id"]])["pct"]}
                      for e in probed_engines],
        "by_market": [{"name": m, "pct": cell([p for p in probes if p["market"] == m])["pct"]} for m in MARKETS],
        "losses": [{**x, "engine_name": ENGINE_NAMES[x["engine"]]} for x in STATE["changes"][client]],
        "near": near[:8], "near_total": len(near),
        "actions": [{"question": b["question"], "engine": b["engine_name"], "status": b["status"],
                     "status_label": STATUS_LABEL[b["status"]],
                     "before": b.get("before"), "after": b.get("after")} for b in STATE["briefs"][client]],
        "leads": {"qualified": sum(x["outcome"] == "qualified" for x in STATE["leads"][client]),
                  "screened_out": sum(x["outcome"] == "screened_out" for x in STATE["leads"][client])},
        "runs": RUNS_PER_CELL, "by_run": run_spread(probes),
        "method": (f"{len(cells)} question and engine pairs x {len(MARKETS)} markets x {RUNS_PER_CELL} runs. "
                   f"A loss is flagged when a cell's named rate falls by more than "
                   f"{round(100 * LOSS_THRESHOLD)} points. {live_probes} of {len(probes)} answers came from "
                   f"live engine calls ({live_engines} of {len(ENGINES)} engines); the rest are simulated."),
    }


@app.get("/api/report")
def report(client: str):
    client_or_404(client)
    return build_report(client)


@app.get("/report")
def report_page_view(request: Request, client: str):
    """The client-facing report as a printable page with the agency's branding."""
    user = request.state.user
    if not user:
        return RedirectResponse("/")
    if user["role"] == "client" and client != user.get("client"):
        raise HTTPException(403, "This account cannot see that client")
    c = client_or_404(client)
    probes = week_probes(client, STATE["week"][client])
    html = report_page.render(
        STATE["brand"], build_report(client), insights.competitor_share(c, probes), insights.source_map(c, probes),
        insights.pillars(c, probes, STATE["briefs"][client]),
        insights.pipeline(c, STATE["leads"][client], conversations(client)))
    audit.log(client, "Service", user["name"], "Client report opened", f"week {STATE['week'][client]}")
    save_state()
    return HTMLResponse(html)


@app.get("/api/audit")
def audit_log(client: str):
    client_or_404(client)
    return audit.recent(client)


@app.post("/api/reset")
def reset(request: Request):
    actor = who(request)
    reset_state()
    audit.log(None, "Service", actor, "Demo reset", "Clients returned to the seeded week; users and branding kept")
    return {"ok": True}
