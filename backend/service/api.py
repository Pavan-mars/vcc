"""Service layer: the API the console calls.

It loads client configuration, runs the agent graphs, records results in the store and
writes an audit event for every step. Modules, in the order of the delivery strategy:
question workspace, probe and monitoring, share-of-answer dashboard, content action,
qualifying agent, fit and routing, client onboarding, reporting and audit.

Every API route needs a signed-in user (see auth.py for the roles). Requests from other
origins are refused, and anything that launches probes or changes state is a POST. The
store is saved to durable storage after each change.
"""
import functools
import json
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response,
                               StreamingResponse)

from .. import config
from ..agents import content, discovery, monitoring, qualification
from ..config import (AGENT_MODELS, BASELINE_WEEK, CLIENTS, CRMS, DEFAULT_DEAL, ENGINES, LOSS_THRESHOLD, MARKETS,
                      PILLARS, ROOT, RUNS_PER_CELL)
from ..connectors import crm, engines, publishing
from ..models import gateway
from ..store import audit, db, persist, snapshot
from ..store.db import STATE
from . import auth, insights, kpis, measure, report_page, sitecheck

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

STORAGE_DOWN = "Storage is not reachable just now. Try again shortly."
OFFLINE_PATHS = {"/api/session", "/api/logout"}   # answered from memory when storage is down
OPEN_PATHS = {"/api/login", "/api/session", "/api/logout", "/api/public/chat"}
ADMIN_PATHS = ("/api/users", "/api/reset")
STAFF_PATHS = ("/api/audit", "/api/discover", "/api/review", "/api/accuracy", "/api/export", "/api/sitecheck",
               "/api/kpis")   # internal working detail, not for client accounts


def save_state():
    """Save whatever changed. A storage failure is reported in the log, not to the caller: the
    change stays in memory and goes out with the next save."""
    try:
        with LOCK:
            snapshot.save()
    except HTTPException:
        raise
    except Exception as exc:
        print(f"[storage] save failed: {type(exc).__name__}: {exc}"[:300])


def commit(change):
    """Make a change to the store so that it holds across server instances.

    Under the service lock: pick up what other instances have written, run the change, and save
    it only if nobody else wrote in between. If somebody did, the store is reloaded and the change
    runs again on the fresh state, so `change` must look everything up again each time it runs and
    must not call outside services. A refusal raised by the change is saved first (it may follow a
    partial change) and then raised."""
    for _ in range(5):
        with LOCK:
            refused, result = None, None
            try:
                snapshot.sync()
            except Exception as exc:
                raise HTTPException(503, STORAGE_DOWN) from exc
            try:
                result = change()
            except HTTPException as exc:
                refused = exc
            try:
                saved = snapshot.save(strict=True)
            except Exception as exc:
                raise HTTPException(503, STORAGE_DOWN) from exc
            if saved:
                if refused:
                    raise refused
                return result
    raise HTTPException(503, "The platform is busy. Try again.")


def mutating(fn):
    """A short handler that changes the store: run as one commit."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return commit(lambda: fn(*args, **kwargs))
    return wrapper


def locked(fn):
    """A handler that only reads the store: held under the lock so a reload cannot swap it mid-read."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with LOCK:
            return fn(*args, **kwargs)
    return wrapper


def caller_of(request):
    """The address a request came from, for rate limits. The connection's own address is used
    unless the deployment says how many proxies sit in front (AEO_TRUSTED_PROXY_HOPS; one on
    Vercel, whose edge replaces the header): then the entry that proxy wrote is taken from the
    right of X-Forwarded-For. Anything further left was supplied by the caller and is ignored."""
    direct = request.client.host if request.client else ""
    try:
        hops = int(os.environ.get("AEO_TRUSTED_PROXY_HOPS") or (1 if os.environ.get("VERCEL") else 0))
    except ValueError:
        hops = 0
    chain = [x.strip() for x in (request.headers.get("x-forwarded-for") or "").split(",") if x.strip()]
    return chain[-hops] if hops > 0 and len(chain) >= hops else direct


def _sync():
    with LOCK:
        snapshot.sync()


@app.middleware("http")
async def guard(request: Request, call_next):
    """Same-origin check, sign-in, role limits, and a save after every change."""
    path = request.url.path
    is_api = path.startswith("/api/")
    # Storage calls can wait on a connection, so they run on a worker thread: the event loop
    # stays free to serve the page and to answer other requests while one is in progress.
    if not _boot["ready"] and not await run_in_threadpool(ensure_started) and path != "/":
        # No store has been loaded, so nothing can be answered from memory either: accounts,
        # clients and the signing key all live in storage. The page itself is a static file.
        return JSONResponse({"detail": STORAGE_DOWN}, status_code=503)
    if path != "/" and _boot["ready"]:
        # Pick up what other instances wrote, for every page that reads the store (pages, the
        # staff documents and the public chat page included). When storage cannot be reached,
        # an existing session and sign-out still answer from memory; everything else says so
        # plainly, a new sign-in included, since an account may have changed since the last read.
        try:
            await run_in_threadpool(_sync)
        except Exception as exc:
            print(f"[storage] sync failed: {type(exc).__name__}: {exc}"[:300])
            if path not in OFFLINE_PATHS:
                return JSONResponse({"detail": STORAGE_DOWN}, status_code=503)
    if is_api:
        origin = request.headers.get("origin")
        site = request.headers.get("sec-fetch-site")
        if (origin and urlsplit(origin).netloc != request.headers.get("host")) or \
                site not in (None, "same-origin", "none"):
            return JSONResponse({"detail": "Cross-origin requests are not accepted"}, status_code=403)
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


def reset_state(claims=True):
    with LOCK:
        if claims:   # weeks and conversations start again, so their claims go too
            persist.clear_claims()
        config.reset_clients()
        # An account tied to a client that no longer exists goes with it, so it cannot come back
        # to life on a later client that happens to get the same id.
        for name, user in list(snapshot.USERS.items()):
            if user["role"] == "client" and user.get("client") not in CLIENTS:
                del snapshot.USERS[name]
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
            reset_state(claims=False)   # another worker starting on the same empty store may hold one
        auth.ensure_secret()
        auth.seed_admin()
        if auth.configured() and not any(u["role"] == "admin" for u in snapshot.USERS.values()):
            # Another worker holds the claim to create the administrator and has not saved it yet.
            # Not ready until the account can be loaded, or the claim lapses and this one makes it.
            raise RuntimeError("the administrator account is not available yet")
        snapshot.save()
        auth.seed_saved()


START_RETRY_SECONDS = 3
_boot = {"ready": False, "tried": None}
_boot_lock = threading.Lock()   # one start attempt at a time


def ensure_started():
    """Start the store if it has not started yet. False while storage cannot be reached.

    When storage is down as the server comes up, the server still comes up: it holds no store,
    answers every request that needs one with a plain message, and tries again on a later request
    (at most once every few seconds). It must not seed a fresh store in memory meanwhile, because
    saving that once storage returned would overwrite what is really stored."""
    if _boot["ready"]:
        return True
    if not _boot_lock.acquire(blocking=False):
        return False   # another request is making the attempt right now; this one does not queue
    try:
        if _boot["ready"]:
            return True
        if _boot["tried"] is not None and time.monotonic() - _boot["tried"] < START_RETRY_SECONDS:
            return False
        try:
            start()
        except Exception as exc:
            _boot["tried"] = time.monotonic()
            print(f"[storage] start-up did not complete: {type(exc).__name__}: {exc}"[:300])
            return False
        _boot["ready"] = True
        return True
    finally:
        _boot_lock.release()


ensure_started()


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
    caller = caller_of(request)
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
@locked
def users():
    return [auth.public(u) for u in snapshot.USERS.values()]


@app.post("/api/users")
@mutating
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
    if True:
        if username in snapshot.USERS:
            raise HTTPException(409, "That username is taken")
        made = auth.set_user(username, password, role, name=str(body.get("name") or username)[:60],
                             client=client if role == "client" else None)
    audit.log(None, "Service", who(request), "User added", f"{username} ({role})")
    return made


@app.post("/api/users/delete")
@mutating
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
                     "routing": {"default": "Sales team", "rules": [], "sla_hours": 24, **(c.get("routing") or {})},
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
@locked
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
@locked
def questions(client: str):
    c = client_or_404(client)
    probed = {p["q"] for p in week_probes(client, STATE["week"][client])}
    return [{**q, "probed": q["id"] in probed, "kind": measure.kind(c, q), "holdout": bool(q.get("holdout"))}
            for q in c["questions"]]


def _set_changed(c, request, change):
    """Record a change to the question set. A set that changes between two runs makes them
    unlike, so every change is kept with the week it was made in and shown beside the score."""
    qs = c.setdefault("qset", {"version": 1, "log": []})
    qs["version"] += 1
    qs["log"].insert(0, {"version": qs["version"], "week": STATE["week"][c["id"]], "change": change[:200],
                         "by": who(request), "at": int(time.time())})
    del qs["log"][200:]


def question_set(c, week):
    qs = c.get("qset") or {"version": 1, "log": []}
    return {"version": qs["version"], "log": qs["log"][:8],
            "before_this_run": sum(e["week"] == week - 1 for e in qs["log"]),
            "since_this_run": sum(e["week"] == week for e in qs["log"])}


def _new_question(c, text, persona=None, stage=None, short=None):
    STATE["qseq"][c["id"]] += 1   # ids are never reused, so a new question cannot inherit old answers
    q = {"id": f"q{STATE['qseq'][c['id']]}", "text": text[:300],
         "short": str(short or text.rstrip("?"))[:48].strip(),
         "persona": persona if persona in config.PERSONAS else config.PERSONAS[0],
         "stage": stage if stage in config.STAGES else config.STAGES[0], "bias": 0.0,
         "since": STATE["week"][c["id"]] + 1}   # the first week this question can be measured
    c["questions"].append(q)
    return q


@app.post("/api/questions")
@mutating
def add_question(request: Request, body: dict = Body(...)):
    c = client_or_404(body.get("client"))
    text = str(body.get("text") or "").strip()
    if len(text) < 8:
        raise HTTPException(400, "Enter the buyer question in full")
    with LOCK:
        q = _new_question(c, text, body.get("persona"), body.get("stage"), body.get("short"))
        _set_changed(c, request, "Added: " + q["text"])
    audit.log(c["id"], "Service", who(request), "Question added", q["text"])
    return q


@app.post("/api/questions/delete")
@mutating
def delete_question(request: Request, body: dict = Body(...)):
    c = client_or_404(body.get("client"))
    with LOCK:   # the at-least-one check and the removal happen together
        q = question_or_404(c, body.get("id"))
        if len(c["questions"]) <= 1:
            raise HTTPException(400, "A client needs at least one question")
        c["questions"][:] = [x for x in c["questions"] if x["id"] != q["id"]]
        # Its stored answers stay in the weeks they were observed, so the text is kept for the export.
        c.setdefault("retired", []).append({k: q.get(k) for k in ("id", "text", "persona", "stage", "holdout")})
        del c["retired"][:-500]
        briefs = STATE["briefs"][c["id"]]
        dropped = sum(b["q"] == q["id"] for b in briefs)
        briefs[:] = [b for b in briefs if b["q"] != q["id"]]
        _set_changed(c, request, "Removed: " + q["text"])
    audit.log(c["id"], "Service", who(request), "Question removed",
              q["text"] + (f" ({dropped} brief(s) removed with it)" if dropped else ""))
    return {"ok": True}


@app.post("/api/questions/holdout")
@mutating
def hold_out(request: Request, body: dict = Body(...)):
    """Mark a question as held out: it is still probed every week, but no content is written for
    it, so it shows what the score does without the work."""
    c = client_or_404(body.get("client"))
    on = bool(body.get("holdout"))
    with LOCK:
        q = question_or_404(c, body.get("id"))
        if on and any(b["q"] == q["id"] for b in STATE["briefs"][c["id"]]):
            raise HTTPException(409, "Content has already been written for this question, so it cannot be held out")
        q["holdout"] = on
        _set_changed(c, request, ("Held out: " if on else "No longer held out: ") + q["text"])
    audit.log(c["id"], "Service", who(request), "Question held out" if on else "Question no longer held out", q["text"])
    return {"ok": True, "holdout": on}


@app.get("/api/discover")
@locked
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
           "priority_note": result.get("priority_note") or "",
           "trace": trace, "by": who(request), "at": time.strftime("%d %b %H:%M")}
    cid = c["id"]

    def record():
        client_or_404(cid)
        STATE["discovery"][cid] = out
    commit(record)
    return out


@app.post("/api/discover/accept")
@mutating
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
        found["priority_note"] = ""
        found["added"] = found.get("added", 0) + len(added)
        if added:
            _set_changed(c, request, f"Added {len(added)} discovered question(s)")
    audit.log(c["id"], "Service", who(request), "Discovered questions added", f"{len(added)} question(s)")
    return {"added": len(added), "questions": len(c["questions"])}


# ------------------------------------------------------------ 2 and 3. monitoring and dashboard


@app.get("/api/soa")
@locked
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
    before, rng, qset = week_probes(client, week - 1), measure.rate(probes)["range"], question_set(c, week)
    hold = measure.holdout(c, probes, before)
    return {"week": week, "next_week": week + 1, "score": trend[-1] if trend else None, "delta": delta, "trend": trend,
            "measured": bool(probes), "first_measurement": bool(probes) and len(trend) < 2,
            "columns": cols, "rows": rows, "aggregate": view != "question",
            "can_run": client not in STATE["running"], "samples": len(probes), "unprobed": unprobed,
            "runs": RUNS_PER_CELL, "by_run": run_spread(probes),
            "range": rng, "split": measure.split(c, probes), "holdout": hold, "question_set": qset,
            "reading": measure.reading(trend[-1] if trend else None, delta, bool(probes) and len(trend) < 2, rng,
                                       hold, probes, before, qset["before_this_run"]),
            "metrics": measure.metrics(c, probes), "cost": measure.run_cost(c, probes),
            "real_brand": bool(c.get("live_only")), "probed_engines": probed_engines,
            "live_answers": sum(p.get("mode") == "live" for p in probes),
            "unsearched": sum(p.get("mode") == "live" and p.get("searched") is False for p in probes),
            "missed_calls": len(missed_calls(client, week)),
            "planned_calls": len(c["questions"]) * len(probed_engines) * len(MARKETS) * RUNS_PER_CELL,
            "shipped": [s for s in STATE["shipped"][client] if s["week"] == week],
            "changes": STATE["changes"][client], "loop": loop_state(client)}


def missed_calls(cid, week):
    """Live calls of that week's run that returned no answer."""
    rec = STATE["missed"].get(cid) or {}
    return rec.get("calls") or [] if rec.get("week") == week else []


def sse(event):
    return "data: " + json.dumps(event) + "\n\n"


def _probe_text(u):
    answers, failed = u.get("answers") or [], u.get("failed") or []
    eid = (answers or failed)[0]["engine"]
    text = f"Probed {ENGINE_NAMES[eid]}: {len(answers)} answers"
    if answers:
        text += f" ({answers[0]['mode']})"
    plain = sum(a.get("searched") is False for a in answers)
    if plain:
        text += f"; {plain} answered without web search"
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
    refusal = measure.budget_refusal(c)   # checked again on the exact plan when the run builds it
    if refusal:
        raise HTTPException(409, refusal)
    with LOCK:
        if client in STATE["running"]:
            raise HTTPException(409, "A probe run is already in progress for this client")
        epoch, current = STATE["epoch"], STATE["week"][client]
        week, previous = current + 1, week_probes(client, current)
        # The week is claimed in shared storage, so another instance cannot run it at the same
        # time. A claim left by a run that stopped is given up after fifteen minutes.
        claim = f"run:{client}:{week}"
        if not persist.claim(claim, ttl=900):
            raise HTTPException(409, "A probe run for this week is already in progress or recorded on another instance")
        token = STATE["running"][client] = object()   # identifies this run, so only it clears the flag

    def gen():
        recorded = False
        try:
            final, missed = {}, []
            audit.log(client, "Service", actor, "Weekly probe started", f"week {week}")
            try:
                for chunk in monitor_graph.stream({"client_id": client, "week": week, "previous": previous},
                                                  stream_mode="updates"):
                    for node, update in chunk.items():
                        final.update({k: v for k, v in update.items() if k not in ("answers", "failed")})
                        missed += [{"q": f["q"], "engine": f["engine"], "market": f["market"], "run": f["run"],
                                    "error": str(f.get("error"))[:120]} for f in update.get("failed") or []]
                        text = NODE_TEXT[node](update)
                        if STATE["epoch"] == epoch:
                            audit.log(client, "Agents", "monitoring graph", node, text)
                        yield sse({"node": node, "text": text})
                        time.sleep(0.35)  # pacing so the trace is readable on screen
            except measure.OverBudget as exc:   # the plan grew past the cap: no engine was called
                audit.log(client, "Service", actor, "Weekly probe refused", str(exc)[:200])
                yield sse({"done": True, "error": str(exc)})
                return
            # The outcome is decided in one commit and reported after the lock is released: a
            # generator that yields while holding the lock would keep it for as long as the reader
            # is slow. The commit first picks up other instances' writes, so a reset or a run
            # recorded elsewhere while this one was in flight is seen here.
            def decide():
                if STATE["epoch"] != epoch or client not in CLIENTS:   # reset while this run was in flight
                    return {"done": True, "cancelled": True}
                if STATE["week"][client] != current:
                    return {"done": True, "error": "Another run recorded this week first, so this one was not saved."}
                if not final["probes"]:   # a real brand whose every call failed: nothing was measured
                    return {"done": True, "error": "No engine returned an answer, so the week was not recorded."}
                if previous:   # freeze last week's score; an unmeasured week leaves no point on the trend
                    STATE["scores"][client][current] = share(previous)
                STATE["runs"][(client, week)] = final["probes"]
                STATE["week"][client] = week
                STATE["changes"][client] = final["changes"]
                STATE["missed"][client] = {"week": week, "calls": missed[:2000]}
                return {"done": True, "summary": final["summary"], "changes": final["changes"]}
            try:
                outcome = commit(decide)
            except HTTPException as exc:
                outcome = {"done": True, "error": str(exc.detail)}
            recorded = "summary" in outcome
            yield sse(outcome)
        finally:
            with LOCK:
                if STATE["running"].get(client) is token:
                    del STATE["running"][client]
            try:   # a recorded week stays claimed; anything else gives the week back
                (persist.finish if recorded else persist.release)(claim)
            except Exception as exc:
                print(f"[storage] run claim not updated: {type(exc).__name__}"[:200])
            save_state()

    return StreamingResponse(gen(), media_type="text/event-stream")


def cell_probes(cid, q, engine, fresh=False):
    """The stored observations behind one grid cell.

    The engine is called again only when asked for a fresh re-probe, or when the stored rows are
    seeded history with no answer text yet; the result then replaces them, so the grid and the
    evidence always show the same thing.
    """
    with LOCK:
        week = STATE["week"][cid]
        have = [p for p in STATE["runs"].get((cid, week), []) if p["q"] == q and p["engine"] == engine]
    if not have:
        return week, []   # not probed yet: the next weekly run picks it up
    if fresh or any("text" not in p for p in have):
        new = monitor_graph.invoke({"client_id": cid, "week": week,
                                    "only": {"q": q, "engine": engine}}).get("probes") or []
        if new:
            def put():   # looked up again here: the store may have been reloaded during the probe
                if cid not in CLIENTS:
                    return
                run = STATE["runs"].setdefault((cid, week), [])
                run[:] = [p for p in run if not (p["q"] == q and p["engine"] == engine)] + new
            commit(put)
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


@app.get("/api/competitors")
@locked
def competitors(client: str):
    c = client_or_404(client)
    return insights.competitor_share(c, week_probes(client, STATE["week"][client]))


@app.get("/api/sources")
@locked
def sources(client: str):
    c = client_or_404(client)
    return insights.source_map(c, week_probes(client, STATE["week"][client]))


@app.get("/api/pillars")
@locked
def pillars(client: str):
    c = client_or_404(client)
    return insights.pillars(c, week_probes(client, STATE["week"][client]), STATE["briefs"][client])


@app.get("/api/review/queue")
@locked
def review_queue(client: str):
    c = client_or_404(client)
    week = STATE["week"][client]
    qmeta = {q["id"]: q for q in c["questions"]}
    rows = measure.review_queue(week_probes(client, week), STATE["reviews"][client], week)
    return {"week": week, "items": [{**r, "question": qmeta[r["q"]]["text"], "engine_name": ENGINE_NAMES[r["engine"]]}
                                    for r in rows]}


@app.post("/api/review")
@mutating
def review(request: Request, body: dict = Body(...)):
    """A person's verdict on one stored answer. It is kept beside the classifier's, never over it."""
    cid = body.get("client")
    client_or_404(cid)
    verdict, framing, accurate = body.get("verdict"), body.get("framing") or None, body.get("accurate")
    if verdict not in measure.VERDICTS or framing not in (None, *measure.FRAMINGS) or accurate not in (None, True, False):
        raise HTTPException(400, "Give a verdict of named, cited or absent")
    week = STATE["week"][cid]
    key = (body.get("q"), body.get("engine"), body.get("market"), body.get("run"))
    probe = next((p for p in week_probes(cid, week) if measure.pkey(p) == key and "text" in p), None)
    if not probe:
        raise HTTPException(404, "That answer is not in this week's observations")
    rec = {"week": week, "q": key[0], "engine": key[1], "market": key[2], "run": key[3], "machine": probe["status"],
           "human": verdict, "accurate": accurate, "framing": framing, "by": who(request), "at": int(time.time()),
           "parser": probe.get("parser")}
    rows = STATE["reviews"][cid]
    rows[:] = [r for r in rows if not (r["week"] == week and (r["q"], r["engine"], r["market"], r["run"]) == key)]
    rows.insert(0, rec)
    del rows[5000:]
    audit.log(cid, "Service", who(request), "Answer reviewed",
              f"{key[0]} on {ENGINE_NAMES.get(key[1], key[1])}: classifier {probe['status']}, reviewer {verdict}")
    return rec


@app.get("/api/accuracy")
@locked
def accuracy(client: str):
    client_or_404(client)
    return measure.accuracy(STATE["reviews"][client])


@app.get("/api/export")
@locked
def export(request: Request, client: str):
    """This week's observations with their evidence, as a spreadsheet file."""
    c = client_or_404(client)
    week = STATE["week"][client]
    text = measure.export_csv(c, week, STATE["runs"].get((client, week), []), STATE["reviews"][client])
    audit.log(client, "Service", who(request), "Observations exported", f"week {week}")
    return Response("\ufeff" + text, media_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="observations-{client}-week{week}.csv"'})


# ------------------------------------------------------------ 4. content action


@app.get("/api/briefs")
@locked
def briefs(client: str):
    client_or_404(client)
    return STATE["briefs"][client]


@app.post("/api/brief")
def brief(request: Request, body: dict = Body(...)):
    cid, q, engine = body.get("client"), body.get("q"), body.get("engine")
    c = client_or_404(cid)
    question = question_or_404(c, q)
    engine_or_404(engine)
    if question.get("holdout"):
        raise HTTPException(409, "This question is held out of content work so it can serve as a comparison. "
                                 "Take it out of the holdout set on the Questions tab to write for it.")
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
    rec = {"id": None, "client": cid, "q": q, "engine": engine, "status": "draft", "week": week,
           "question": question["short"], "engine_name": ENGINE_NAMES[engine], "requested_by": who(request),
           "created": time.strftime("%H:%M:%S"), "trace": trace, **result}
    def record():
        # Looked up again: the question may have been held out or removed while the draft was written.
        if question_or_404(client_or_404(cid), q).get("holdout"):
            raise HTTPException(409, "This question was held out while the brief was being written, so the "
                                     "brief was not saved.")
        rec["id"] = db.next_id("b")   # numbered inside the commit, so two instances cannot share an id
        STATE["briefs"][cid][:] = [b for b in STATE["briefs"][cid]
                                   if not (b["q"] == q and b["engine"] == engine and b["status"] != "verified")]
        STATE["briefs"][cid].insert(0, rec)
    commit(record)
    return rec


def brief_or_404(cid, bid):
    client_or_404(cid)
    rec = next((b for b in STATE["briefs"][cid] if b["id"] == bid), None)
    if not rec:
        raise HTTPException(404, "Unknown brief")
    return rec


@app.post("/api/brief/approve")
@mutating
def approve(request: Request, body: dict = Body(...)):
    """The signed-in user is the reviewer of record."""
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
    actor = who(request)

    # Each step looks the brief up again inside its own commit: the publish and the re-probe call
    # outside services, and the store may be reloaded from another instance while they run.
    def claim():
        rec = brief_or_404(body.get("client"), body.get("id"))
        if rec["status"] not in ("approved", "shipped"):
            raise HTTPException(409, "A reviewer must approve the brief before it ships")
        if not any(x["id"] == rec["q"] for x in CLIENTS[rec["client"]]["questions"]):
            raise HTTPException(409, "The question this brief targets has been removed")
        first = rec["status"] == "approved"
        if first:
            rec["status"] = "shipped"   # claimed here, so a second request cannot publish it again
        return dict(rec), first, STATE["week"][rec["client"]], share(week_probes(rec["client"], STATE["week"][rec["client"]]))

    snap, first, week, before = commit(claim)
    cid, q, engine, bid = snap["client"], snap["q"], snap["engine"], snap["id"]
    if first:
        published = publishing.publish(CLIENTS[cid], snap)

        def record_publish():
            rec = brief_or_404(cid, bid)
            rec["publish"], rec["before"] = published, before
            audit.log(cid, "Connectors", "publishing", f"Publish ({published['mode']})",
                      f"{len(published['actions'])} placement(s) for {rec['question']}, by {actor}")
            if not CLIENTS[cid].get("live_only"):
                engines.FIXES.add((cid, q, engine))   # simulated engines now answer with the brand named
        commit(record_publish)
    _, fresh = cell_probes(cid, q, engine, fresh=True)
    if not fresh:
        raise HTTPException(409, "The re-probe returned no answers; the brief stays published but unverified")

    def finish():
        rec = brief_or_404(cid, bid)
        after = share(week_probes(cid, week))
        result = cell(fresh)
        rec.update(after=after, reprobe=result, simulated=all(p["mode"] == "simulated" for p in fresh))
        if result["status"] == "named" and rec["status"] != "verified":
            rec["status"] = "verified"
            STATE["shipped"][cid].append({"question": rec["question"], "engine": rec["engine_name"],
                                          "before": rec["before"], "after": after, "week": week})
        audit.log(cid, "Agents", "monitoring graph", "Re-probe after content change",
                  f"Named in {result['named']} of {result['total']} probes; share of answer {rec['before']}% to {after}%"
                  + ("" if rec["status"] == "verified" else " (not yet verified)"))
        return rec
    return commit(finish)


# ------------------------------------------------------------ 5 and 6. qualifying agent, fit and routing


def widget_key(cid):
    """The key a client's public chat page carries: derived from the server secret, so it survives a reset."""
    return auth.sign("widget:" + cid)[:24]


_public_hits = {}   # caller address -> times of recent public chat messages


@app.get("/api/widget")
@locked
def widget_link(client: str):
    client_or_404(client)
    return {"url": f"/widget?client={client}&key={widget_key(client)}"}


@app.get("/widget")
@locked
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
    caller = caller_of(request)
    now = time.time()
    for k in [k for k, v in _public_hits.items() if now - v[-1] > 600]:
        del _public_hits[k]
    hits = [t for t in _public_hits.get(caller, []) if now - t < 600]
    if len(hits) >= 40 or len(_public_hits) > 20_000:
        raise HTTPException(429, "Too many messages. Please try again in a few minutes.")
    _public_hits[caller] = hits + [now]
    sid = body.get("session")
    # What the page saw of the visit: the address the visitor came from and the utm_source on the
    # link. They come from the visitor's browser, so they are evidence of a referral and not proof:
    # the lead records them as reported and unverified.
    visit = {k: re.sub(r"[\x00-\x1f]", "", str(body.get(k) or ""))[:200]
             for k in ("referrer", "utm_source", "utm_medium", "utm_campaign", "landing")}
    out = run_chat({"client": cid, "message": body.get("message"),
                    "session": "w-" + sid if isinstance(sid, str) else None}, visit=visit)
    return {"reply": out["reply"], "outcome": out["outcome"] if out["outcome"] != "delivery_failed" else "asking"}


def _first_lead(body, visit):
    """A conversation's starting record, saying only what is known about where the buyer came from.

    From the public chat page that is the visit itself: an AI engine in the referrer or utm_source
    is recorded as an observed referral, at a confidence that reflects that the browser reported it
    and nothing verified it; anything else is a plain website chat. From the console it is the demo
    scenario the operator picked, and it is labelled as a demo so it is never mistaken for a visit."""
    if visit is None:
        engine, asked = str(body.get("engine") or "Perplexity")[:40], str(body.get("question_asked") or "")[:300]
        return {"source": "AI search referral (demo scenario)", "question_asked": asked, "engine": engine,
                "persona": str(body.get("persona") or "Operations lead")[:40],
                "attribution": {"basis": "demo", "engine": engine, "evidence": "scenario chosen in the console"},
                "trail": [f"Demo scenario: asked {engine}" + (f' "{asked}"' if asked else ""), "Opened the chat"]}
    by_referrer = qualification.engine_from_host(visit["referrer"])
    engine = by_referrer or qualification.engine_from_source(visit["utm_source"])
    host = engines.domain_of(visit["referrer"]) if visit["referrer"] else ""
    # The campaign and landing page as the page reported them; kept as context, never as proof of an AI referral.
    kept = {k: v for k, v in visit.items() if v and k != "referrer"}
    if host:
        kept["referrer"] = host
    if engine:
        via = f"referrer {host}" if by_referrer else f"utm_source {visit['utm_source']}"
        # The page reports both values from the visitor's browser and the server cannot check them:
        # a link tag is the weaker of the two, since anyone can add one to a link.
        return {"source": "AI search referral (observed)", "question_asked": "", "engine": engine,
                "persona": "Website visitor", "visit": kept,
                "attribution": {"basis": "observed", "engine": engine, "confidence": "medium" if by_referrer else "low",
                                "evidence": via + ", as reported by the visitor's browser (not verified)"},
                "trail": [f"Arrived from {engine} ({via})", "Opened the chat"]}
    return {"source": "Website chat", "question_asked": "", "engine": "", "persona": "Website visitor", "visit": kept,
            "attribution": {"basis": "none", "engine": None,
                            "evidence": f"referrer {host}" if host else "no referrer"},
            "trail": ([f"Arrived from {host}"] if host else []) + ["Opened the chat"]}


@app.post("/api/chat")
def chat(body: dict = Body(...)):
    return run_chat(body)


def run_chat(body, visit=None):
    """One turn of a buyer conversation. `visit` is what the public chat page saw of the visit;
    without it the turn comes from the console's demo scenario."""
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
        with LOCK:
            epoch = STATE["epoch"]
            session = STATE["sessions"].setdefault(key, {"lead": _first_lead(body, visit), "closed": False})
            closed, lead, crm_id = session["closed"], dict(session["lead"]), STATE["crm"][cid]
        over = {"reply": "This conversation is closed. Start a new buyer to try again.", "outcome": "closed",
                "lead": lead, "fit": lead.get("fit", {}), "trace": []}
        if closed:
            return over
        trace, result = [], {}
        # The push key lets the CRM adapter send this conversation's lead once, whichever instance
        # or retry gets there.
        for chunk in qualify_graph.stream({"client_id": cid, "message": message, "lead": lead, "crm_id": crm_id,
                                           "push_key": f"{cid}:{sid}"}, stream_mode="updates"):
            for node, update in chunk.items():
                trace.append(node)
                result.update(update)
                audit.log(cid, "Agents", "qualification graph", node, f"conversation {sid}",
                          model=update.get("extracted_by") if node == "extract" else None)
        who_ = result["lead"].get("company") or result["lead"].get("vertical") or "buyer"

        def record():
            # A demo reset, or the client's removal, while the agent was working: this turn belongs
            # to a store that no longer exists, so nothing of it is written into the new one.
            if STATE["epoch"] != epoch or cid not in CLIENTS:
                return "reset"
            live = STATE["sessions"].setdefault(key, session)   # the stored one, if the store was reloaded
            if live.get("closed"):
                return "closed"   # another instance finished this conversation first
            live["lead"] = result["lead"]
            if result["outcome"] in ("qualified", "screened_out"):
                live["closed"] = True
                if not any(x["id"] == sid for x in STATE["leads"][cid]):
                    STATE["leads"][cid].insert(0, {"id": sid, "outcome": result["outcome"], "lead": result["lead"],
                                                   "crm": result.get("crm_result"), "at": time.strftime("%H:%M:%S"),
                                                   "created": int(time.time())})
                if result["outcome"] == "qualified":
                    audit.log(cid, "Connectors", "CRM adapter", f"Lead routed ({result['crm_result']['mode']})",
                              f"{who_} to {result['crm_result']['crm']}")
                else:
                    failed = ", ".join([k for k, v in result["fit"].items() if v is False]
                                       + (result["lead"].get("disqualifiers") or []))
                    audit.log(cid, "Agents", "qualification graph", "Buyer screened out", f"{who_}: {failed}")
            elif result["outcome"] == "delivery_failed":
                audit.log(cid, "Connectors", "CRM adapter", "Lead push failed",
                          f"{who_} to {result['crm_result']['crm']}: {result['crm_result']['detail']}")
            return "ok"
        state = commit(record)
        if state == "reset":
            return {**over, "reply": "The demo was reset while this message was being handled. Start a new buyer."}
        if state == "closed":
            return over
    return {"reply": result["reply"], "outcome": result["outcome"], "lead": result["lead"],
            "fit": result["fit"], "criteria": c["criteria"], "crm": result.get("crm_result"),
            "trace": trace, "extracted_by": result.get("extracted_by"), "replied_by": result.get("replied_by")}


@app.get("/api/leads")
@locked
def leads(client: str):
    c = client_or_404(client)
    hours = sla_hours(c)
    return [{**x, "overdue": kpis.lead_overdue(x, hours)} for x in STATE["leads"][client]]


def sla_hours(c):
    return (c.get("routing") or {}).get("sla_hours") or 24


def _request_id(body):
    """The caller's id for one submission, so a retry of it is recognised and not recorded twice."""
    rid = body.get("request_id")
    return rid[:64] if isinstance(rid, str) and re.fullmatch(r"[A-Za-z0-9_-]{8,64}", rid) else None


SALES_STATUS = {"accepted": "Accepted by sales", "rejected": "Rejected by sales", "meeting": "Meeting booked",
                "opportunity": "Opportunity created", "won": "Closed won", "lost": "Closed lost"}


@app.post("/api/leads/feedback")
@mutating
def lead_feedback(request: Request, body: dict = Body(...)):
    """What sales did with a lead. This is what lets the fit criteria be checked against outcomes."""
    cid = body.get("client")
    client_or_404(cid)
    status = body.get("status")
    if status not in SALES_STATUS:
        raise HTTPException(400, "Unknown sales status")
    lead = next((x for x in STATE["leads"][cid] if x["id"] == body.get("id")), None)
    if not lead:
        raise HTTPException(404, "Unknown lead")
    if lead["outcome"] != "qualified":
        raise HTTPException(409, "Only a lead that was passed to sales can have a sales outcome")
    try:
        value = max(0, int(float(body["value"]))) if body.get("value") not in (None, "") else None
    except (TypeError, ValueError):
        raise HTTPException(400, "Deal value must be a number")
    rid = _request_id(body)
    step = {"status": status, "reason": str(body.get("reason") or "").strip()[:200], "value": value,
            "by": who(request), "at": int(time.time()), "request": rid}
    sales = lead.setdefault("sales", {"history": []})
    last = sales["history"][-1] if sales["history"] else {}
    # A repeat of a submission already recorded (the same request, or the same content sent again
    # straight after) adds nothing.
    if (rid and any(h.get("request") == rid for h in sales["history"])) or \
            all(last.get(k) == step[k] for k in ("status", "reason", "value", "by")):
        return lead
    sales["history"].append(step)
    del sales["history"][:-60]
    sales["status"] = status
    # A later update that leaves the value or the reason blank keeps what was recorded before.
    if value is not None:
        sales["value"] = value
    if step["reason"]:
        sales["reason"] = step["reason"]
    sales.setdefault("value", None)
    sales.setdefault("reason", "")
    audit.log(cid, "Service", who(request), "Sales outcome recorded",
              f"{lead['lead'].get('company') or 'lead'}: {SALES_STATUS[status]}")
    return lead


@app.get("/api/pipeline")
@locked
def pipeline(client: str):
    c = client_or_404(client)
    return insights.pipeline(c, STATE["leads"][client], conversations(client), sla_hours(c))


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
@mutating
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
    if True:   # the whole handler is one commit, so the name check and the creation happen together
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
@mutating
def settings(request: Request, body: dict = Body(...)):
    """Every part of the request is checked before any of it is applied, so a request that is
    refused changes nothing."""
    apply = []   # (change, audit action, audit detail, client id)
    if any(k in body for k in ("crm", "criteria", "deal", "routing")):
        c = client_or_404(body.get("client"))
        if "routing" in body:
            raw = body["routing"] if isinstance(body["routing"], dict) else {}
            rules = []
            for r in (raw.get("rules") if isinstance(raw.get("rules"), list) else [])[:30]:
                r = r if isinstance(r, dict) else {}
                field, value, team = (str(r.get(k) or "").strip()[:60] for k in ("field", "value", "team"))
                if field not in qualification.ROUTE_FIELDS or not value or not team:
                    raise HTTPException(400, "Each routing rule needs a field (region, vertical or "
                                             "project_scope), a value and a team")
                if field == "region":
                    value = _region(value)
                rules.append({"field": field, "value": value, "team": team})
            try:
                hours = min(max(int(raw.get("sla_hours") or 24), 1), 720)
            except (TypeError, ValueError):
                raise HTTPException(400, "The response time is a number of hours")
            routing = {"default": str(raw.get("default") or "").strip()[:60] or "Sales team", "rules": rules,
                       "sla_hours": hours}
            apply.append((lambda: c.__setitem__("routing", routing), "Lead routing changed",
                          f"{len(rules)} rule(s), default team {routing['default']}", c["id"]))
        if "crm" in body:
            if body["crm"] not in CRM_IDS:
                raise HTTPException(400, "Unsupported CRM")
            apply.append((lambda: STATE["crm"].__setitem__(c["id"], body["crm"]), "CRM connector changed",
                          body["crm"], c["id"]))
        if "criteria" in body:
            crit = body["criteria"] if isinstance(body["criteria"], dict) else {}
            if "min_staff" not in crit and "regions" not in crit:
                raise HTTPException(400, "Minimum staff must be a number")
            wanted, said = {}, []
            if "min_staff" in crit:
                try:
                    wanted["min_staff"] = max(0, int(crit["min_staff"]))
                except (TypeError, ValueError):
                    raise HTTPException(400, "Minimum staff must be a number")
                said.append(f"min_staff {wanted['min_staff']}")
            if "regions" in crit:
                given = crit["regions"] if isinstance(crit["regions"], list) else None
                if given is None:
                    raise HTTPException(400, "Regions served is a list")
                wanted["regions"] = list(dict.fromkeys(_region(x) for x in given[:20]))
                said.append("regions served: " + (", ".join(wanted["regions"]) or "any"))
            apply.append((lambda: c["criteria"].update(wanted), "Fit criteria changed", "; ".join(said), c["id"]))
        if "deal" in body:
            deal = _deal(body["deal"], {**DEFAULT_DEAL, **(c.get("deal") or {})})
            apply.append((lambda: c.__setitem__("deal", deal), "Deal assumptions changed",
                          f"average ${deal['avg_value']:,}, close rate {round(100 * deal['close_rate'])}%", c["id"]))
    if "brand" in body:
        raw = body["brand"] if isinstance(body["brand"], dict) else {}
        agency = str(raw.get("agency") or "").strip()[:60]
        accent = str(raw.get("accent") or "").strip()
        if not agency:
            raise HTTPException(400, "The agency name cannot be empty")
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", accent):
            raise HTTPException(400, "The accent colour is a six-digit hex value such as #4338ca")
        brand = {"agency": agency, "accent": accent, "footer": str(raw.get("footer") or "").strip()[:100]}
        apply.append((lambda: STATE.__setitem__("brand", brand), "Report branding changed", agency, None))
    if "agent_model" in body:
        if body["agent_model"] not in {m["id"] for m in AGENT_MODELS} | {gateway.agent_status()["model"]}:
            raise HTTPException(400, "Unsupported agent model")
    for do, action, detail, cid in apply:
        do()
        audit.log(cid, "Service", who(request), action, detail)
    if "agent_model" in body:
        gateway.set_agent_model(body["agent_model"])
    return {"agent": gateway.agent_status(refresh=True), "routes": gateway.routes(), "crm": STATE["crm"],
            "brand": STATE["brand"]}


def _region(value):
    """A region as the qualifying agent records it, or a refusal naming the ones it can recognise."""
    name = next((r for r in qualification.REGION_WORDS if r.lower() == str(value or "").strip().lower()), None)
    if not name:
        raise HTTPException(400, "Unknown region. The regions the agent can recognise are: "
                                 + ", ".join(qualification.REGION_WORDS))
    return name


# ------------------------------------------------------------ website check, backlog and pilot scorecard


@app.get("/api/sitecheck")
@locked
def last_sitecheck(client: str):
    client_or_404(client)
    return STATE["sitecheck"][client] or {"checks": None}


@app.post("/api/sitecheck")
def run_sitecheck(request: Request, body: dict = Body(...)):
    """Read the client's site as a crawler would. The fetching is done outside the store's lock;
    only the result is saved. A demo client has no real site, so it gets a marked example."""
    cid = body.get("client")
    with LOCK:
        c = client_or_404(cid)
        real, domain, demo = bool(c.get("live_only")), c["domain"], {"domain": c["domain"]}
    started = time.time()
    try:
        result = sitecheck.run(domain) if real else sitecheck.illustrative(demo)
    except sitecheck.Blocked as exc:
        raise HTTPException(400, str(exc))
    result["started"] = started
    actor = who(request)

    def store():
        client_or_404(cid)
        kept = STATE["sitecheck"][cid]
        if kept and kept.get("started", 0) > started:
            return kept   # a check that began later has already been saved: it stays the latest
        STATE["sitecheck"][cid] = result
        s = result["summary"]
        audit.log(cid, "Agents", "website check", "Site checked" if real else "Site check (example)",
                  f"{result['domain']}: {s['fail']} fault(s), {s['warn']} warning(s), {s['pass']} passed; run by {actor}")
        return result
    return commit(store)


TASK_STATUS = ("open", "in progress", "done", "dropped")


def _task_fields(body, base=None):
    t = dict(base or {})
    for key, limit in (("title", 140), ("issue", 600), ("action", 600), ("evidence", 300), ("owner", 60),
                       ("outcome", 300), ("pillar", 40), ("source", 40), ("ref", 80)):
        if key in body:
            t[key] = str(body.get(key) or "").strip()[:limit]
    if "due" in body:
        due = str(body.get("due") or "").strip()
        if due:
            try:
                time.strptime(due, "%Y-%m-%d")
            except ValueError:
                raise HTTPException(400, "The due date is written as YYYY-MM-DD")
        t["due"] = due
    return t


def _task_view(t):
    return {**t, "overdue": kpis.overdue(t)}


@app.get("/api/backlog")
@locked
def backlog(client: str):
    client_or_404(client)
    tasks = STATE["backlog"][client]
    return {"items": [_task_view(t) for t in tasks], "summary": kpis.backlog_summary(tasks), "statuses": TASK_STATUS}


def _add_task(cid, request, fields):
    if len(fields.get("title") or "") < 4:
        raise HTTPException(400, "Give the task a title")
    now = int(time.time())
    task = {"issue": "", "action": "", "evidence": "", "owner": "", "due": "", "outcome": "", "pillar": "",
            "source": "manual", "ref": "", **fields, "id": db.next_id("t"), "status": "open", "created": now,
            "created_by": who(request), "done_at": None,
            "history": [{"status": "open", "by": who(request), "at": now, "note": "Created"}]}
    STATE["backlog"][cid].insert(0, task)
    del STATE["backlog"][cid][500:]
    return task


@app.post("/api/backlog")
@mutating
def add_task(request: Request, body: dict = Body(...)):
    """An optimisation task: the issue, the evidence for it, what to do, who owns it, by when,
    and what it is expected to change."""
    cid = body.get("client")
    client_or_404(cid)
    rid = _request_id(body)
    again = next((t for t in STATE["backlog"][cid] if rid and t.get("request") == rid), None)
    if again:   # the same submission sent twice: the task it made is returned, not a second one
        return _task_view(again)
    task = _add_task(cid, request, {**_task_fields(body), "request": rid})
    audit.log(cid, "Service", who(request), "Backlog task added", task["title"])
    return _task_view(task)


@app.post("/api/backlog/from-check")
@mutating
def tasks_from_check(request: Request, body: dict = Body(...)):
    """Turn website-check findings into backlog tasks. A finding that already has an open task is
    skipped; a person still sets the owner and the date."""
    cid = body.get("client")
    client_or_404(cid)
    check = STATE["sitecheck"][cid]
    ids = {i for i in (body.get("ids") if isinstance(body.get("ids"), list) else []) if isinstance(i, str)}
    if not check or not ids:
        raise HTTPException(400, "Run the website check and pick at least one finding")
    have = {t["ref"] for t in STATE["backlog"][cid] if t["source"] == "website check" and t["status"] in ("open", "in progress")}
    added = []
    for f in check["checks"]:
        if f["id"] in ids and f["status"] in ("fail", "warn") and f["id"] not in have:
            added.append(_add_task(cid, request, _task_fields({
                "title": f["title"], "issue": f["detail"], "action": f["fix"], "evidence": f["evidence"],
                "pillar": f["pillar"], "source": "website check", "ref": f["id"],
                "outcome": "The next website check passes this item."})))
    audit.log(cid, "Service", who(request), "Backlog tasks added from the website check", f"{len(added)} task(s)")
    return {"added": len(added)}


@app.post("/api/backlog/update")
@mutating
def update_task(request: Request, body: dict = Body(...)):
    cid = body.get("client")
    client_or_404(cid)
    task = next((t for t in STATE["backlog"][cid] if t["id"] == body.get("id")), None)
    if not task:
        raise HTTPException(404, "Unknown task")
    status = body.get("status", task["status"])
    if status not in TASK_STATUS:
        raise HTTPException(400, "Unknown task status")
    fields = _task_fields({k: body[k] for k in ("owner", "due", "outcome", "action") if k in body})
    if status in ("in progress", "done") and not (fields.get("owner", task["owner"])):
        raise HTTPException(400, "Name an owner before the task is started or finished")
    task.update(fields)
    if status != task["status"] or body.get("note"):
        task["history"].append({"status": status, "by": who(request), "at": int(time.time()),
                                "note": str(body.get("note") or "")[:300]})
        del task["history"][:-40]
    if status != task["status"]:
        task["done_at"] = int(time.time()) if status == "done" else None
        task["status"] = status
        audit.log(cid, "Service", who(request), "Backlog task " + status, task["title"])
    return _task_view(task)


@app.get("/api/kpis")
@locked
def pilot_kpis(client: str):
    c = client_or_404(client)
    week = STATE["week"][client]
    probes, before = week_probes(client, week), week_probes(client, week - 1)
    planned = len(c["questions"]) * len(engines.engines_for(c)) * len(MARKETS) * RUNS_PER_CELL
    return {"week": week, **kpis.build(
        c, probes, planned, missed_calls(client, week), STATE["reviews"][client], measure.holdout(c, probes, before),
        measure.run_cost(c, probes), STATE["backlog"][client], STATE["sitecheck"][client], STATE["briefs"][client],
        STATE["leads"][client], conversations(client), sla_hours(c))}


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
    missed = missed_calls(client, week)
    unsearched = sum(p.get("mode") == "live" and p.get("searched") is False for p in probes)
    coverage = f"{live_probes} of {len(probes)} answers came from live engine calls ({live_engines} of {len(ENGINES)} engines)"
    if unsearched:
        coverage += f", {unsearched} of them answered without web search"
    coverage += "." if c.get("live_only") else "; the rest are simulated."
    if missed:
        coverage += (f" {len(missed)} planned call(s) returned no answer and are left out of every figure; "
                     "they are not replaced by simulated answers.")
    return {
        "client": c["name"], "week": week, "score": share(probes), "trend": trend,
        "measured": bool(probes), "first_measurement": bool(probes) and len(trend) < 2,
        "delta": round(share(probes) - prev, 1) if prev is not None else 0,
        "probes": len(probes), "named": sum(p["status"] == "named" for p in probes),
        "cited": sum(p["status"] == "cited" for p in probes),
        "absent": sum(p["status"] == "absent" for p in probes),
        "by_engine": [{"name": e["name"], "pct": cell([p for p in probes if p["engine"] == e["id"]])["pct"],
                       "measured": True} for e in probed_engines],
        # A market with no recorded answers is not measured, which is not the same as 0%.
        "by_market": [{"name": m, "pct": cell(rows)["pct"] if rows else None, "measured": bool(rows)}
                      for m in MARKETS for rows in [[p for p in probes if p["market"] == m]]],
        "missed_calls": len(missed), "unsearched": unsearched,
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
                   f"{round(100 * LOSS_THRESHOLD)} points. " + coverage),
    }


@app.get("/api/report")
@locked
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
    with LOCK:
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
@locked
def audit_log(client: str):
    client_or_404(client)
    return audit.recent(client)


@app.post("/api/reset")
@mutating
def reset(request: Request):
    actor = who(request)
    reset_state()
    audit.log(None, "Service", actor, "Demo reset",
              "Clients returned to the seeded week; staff users and branding kept, accounts of removed clients deleted")
    return {"ok": True}
