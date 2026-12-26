"""Answer-engine probes: live where an API key is configured, simulated otherwise.

The classifier always runs on the answer text, so the same code path scores
simulated and live answers.
"""
import hashlib
import os
import re

from ..models import gateway as llm
from ..config import BASELINE_WEEK, CLIENTS, ENGINE_BASE, ENGINES, MARKET_BASE

FIXES = set()  # (client_id, question_id, engine_id) cells where a content change has shipped



def _unit(*parts):
    digest = hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()
    return int(digest[:8], 16) / 0xFFFFFFFF


def engine_mode(engine):
    if engine["access"] == "api" and os.environ.get(engine["key_env"]):
        return "live"
    return "simulated"


def _sim_status(client, q, engine_id, market, week, run=0):
    drop = client.get("scripted_drop") or {}
    scripted = drop.get("q") == q["id"] and drop.get("engine") == engine_id
    if (client["id"], q["id"], engine_id) in FIXES:
        return "named"
    if scripted:
        return "absent" if week >= drop["week"] else "named"
    w = min(week, BASELINE_WEEK)
    strength = 0.25 + 0.011 * w + q["bias"] + ENGINE_BASE[engine_id] + MARKET_BASE[market]
    if client["id"] == "mars":
        strength -= 0.10
    # Each run of the same probe lands slightly differently, as real engine answers do.
    r = _unit(client["id"], q["id"], engine_id, market) + (_unit(client["id"], q["id"], engine_id, market, "run", run, week) - 0.5) * 0.16
    if r < strength:
        return "named"
    return "cited" if r < strength + 0.22 else "absent"


def _sim_answer(client, q, engine_id, market, week, run=0):
    status = _sim_status(client, q, engine_id, market, week, run)
    seed = _unit(client["id"], q["id"], engine_id, market, "order", run)
    comps = client["competitors"][:]
    comps = comps[int(seed * 3):] + comps[:int(seed * 3)]
    names = comps[:3]
    if status == "named":
        names.insert(int(seed * 10) % 3, client["name"])
        names = names[:3]
    srcs = client["sources"]
    start = int(seed * len(srcs))
    cited = [srcs[(start + i) % len(srcs)] for i in range(3)]
    if status in ("named", "cited"):
        cited[int(seed * 7) % 3] = client["domain"] + "/insights"
    lines = [f"{i + 1}. {n}: frequently mentioned for relevant project experience." for i, n in enumerate(names)]
    text = (f"For buyers in {market}, the options most often recommended for this are:\n"
            + "\n".join(lines) + "\nShortlist on comparable projects, references and support cover.")
    return {"text": text, "citations": cited, "mode": "simulated"}


def probe(client_id, q, engine, market, week, run=0):
    client = CLIENTS[client_id]
    if engine_mode(engine) == "live":
        out = llm.chat(engine["base_url"], os.environ.get(engine["model_env"], engine["model"]),
                       [{"role": "system", "content": f"The user is a business buyer located in {market}."},
                        {"role": "user", "content": q["text"]}],
                       api_key=os.environ[engine["key_env"]])
        if "text" in out:
            return {"text": out["text"], "citations": out["citations"], "mode": "live"}
    return _sim_answer(client, q, engine["id"], market, week, run)


def classify(client_id, answer):
    """named = brand appears in the answer; cited = only its domain is a source; else absent."""
    client = CLIENTS[client_id]
    text = answer["text"]
    lowered = text.lower()
    for alias in client["aliases"]:
        hit = re.search(r"\b" + re.escape(alias.lower()) + r"\b", lowered)
        if hit:
            rank = None
            for line in text.splitlines():
                m = re.match(r"\s*(\d+)[.)]\s", line)
                if m and alias.lower() in line.lower():
                    rank = int(m.group(1))
            return {"status": "named", "rank": rank}
    blob = lowered + " " + " ".join(answer.get("citations") or []).lower()
    if client["domain"].lower() in blob:
        return {"status": "cited", "rank": None}
    return {"status": "absent", "rank": None}


def engine_catalogue():
    return [{"id": e["id"], "name": e["name"], "access": e["access"], "mode": engine_mode(e),
             "note": e.get("note", "")} for e in ENGINES]
