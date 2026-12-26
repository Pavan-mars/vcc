"""Answer-engine probes: live where an API key is configured, simulated otherwise.

The classifier always runs on the answer text, so the same code path scores
simulated and live answers.
"""
import hashlib
import os
import re
import time

from ..models import gateway as llm
from ..config import BASELINE_WEEK, CLIENTS, ENGINE_BASE, ENGINES, MARKET_BASE

# Recorded with every observation, so a change in how answers are asked for or read can be told
# apart from a change in the answers themselves. Raise one when the prompt or classify() changes.
PROMPT_VERSION = "p1"
PARSER_VERSION = "c1"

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
    # Each listed competitor has its own strength, shifted a little per question and engine, so
    # they are named at different rates and the client is not always last.
    comps = []
    for i, name in enumerate(client["competitors"]):
        strength = (0.62, 0.47, 0.33)[i % 3] + (_unit(client["id"], name, q["id"], engine_id) - 0.5) * 0.3
        if _unit(client["id"], name, q["id"], engine_id, market, run, week) < strength:
            comps.append(name)
    if comps:
        cut = int(seed * len(comps))
        comps = comps[cut:] + comps[:cut]
    elif status != "named" and client["competitors"]:   # an answer always names someone
        comps = [client["competitors"][int(seed * len(client["competitors"]))]]
    names = comps[:2] if status == "named" else comps[:3]   # room for the brand in a list of three
    if status == "named":
        names.insert(int(seed * 10) % (len(names) + 1), client["name"])
    srcs = client["sources"]
    start = int(seed * len(srcs))
    cited = [srcs[(start + i) % len(srcs)] for i in range(3)]
    if status in ("named", "cited"):
        cited[int(seed * 7) % 3] = client["domain"] + "/insights"
    lines = [f"{i + 1}. {n}: frequently mentioned for relevant project experience." for i, n in enumerate(names)] \
        or ["No single provider stands out in the sources found."]
    text = (f"For buyers in {market}, the options most often recommended for this are:\n"
            + "\n".join(lines) + "\nShortlist on comparable projects, references and support cover.")
    return {"text": text, "citations": cited, "mode": "simulated", "model": "simulated",
            "prompt": PROMPT_VERSION, "at": int(time.time())}


MARKET_COUNTRY = {"United States": "US", "Canada": "CA", "India": "IN"}   # Europe is not one country


def _live_answer(engine, question, market):
    """Ask a live engine with its web search switched on, located in the market where the engine
    takes a country. Falls back to a plain chat call if the search options are refused."""
    key = os.environ[engine["key_env"]]
    model = os.environ.get(engine["model_env"], engine["model"])
    country = MARKET_COUNTRY.get(market)
    messages = [{"role": "system", "content": f"The user is a business buyer located in {market}."},
                {"role": "user", "content": question}]
    if engine["id"] == "gemini":
        out = llm.gemini_grounded(model, messages, key)
        if out.get("text"):
            return {**out, "searched": True}
        # The plain endpoint has no search grounding: the answer is live but not from a web search.
        return {**llm.chat(engine["base_url"], model, messages, api_key=key, timeout=LIVE_TIMEOUT), "searched": False}
    extra = None
    if engine["id"] == "chatgpt":
        loc = {"user_location": {"type": "approximate", "approximate": {"country": country}}} if country else {}
        extra = {"web_search_options": loc}
    elif engine["id"] == "perplexity" and country:
        extra = {"web_search_options": {"user_location": {"country": country}}}
    out = llm.chat(engine["base_url"], model, messages, api_key=key, timeout=LIVE_TIMEOUT, extra=extra)
    # Perplexity's sonar models always search. ChatGPT searched unless its search options were
    # refused and the call was repeated without them on a model that is not a search model.
    searched = engine["id"] == "perplexity" or not out.get("bare") or "search" in model
    return {**out, "searched": searched}


LIVE_TIMEOUT = float(os.environ.get("AEO_LIVE_TIMEOUT", "30"))


def probe(client_id, q, engine, market, week, run=0):
    """One answer from one engine.

    A client flagged live_only is a real brand: it gets live answers only, so a failed or
    unavailable engine returns an error and no answer text. Every other client is demo data and is
    always simulated, whichever API keys are set, so the seeded story does not change under it.
    """
    client = CLIENTS[client_id]
    if not client.get("live_only"):
        return _sim_answer(client, q, engine["id"], market, week, run)
    if engine_mode(engine) != "live":
        return {"error": "no live access to this engine"}
    out = _live_answer(engine, q["text"], market)
    if out.get("text"):
        return {"text": out["text"], "citations": out["citations"], "mode": "live",
                "searched": bool(out.get("searched")), "prompt": PROMPT_VERSION, "at": int(time.time()),
                "model": os.environ.get(engine["model_env"], engine["model"])}
    return {"error": out.get("error") or "empty answer"}


def domain_of(cite):
    """The bare host of a URL or domain, lower case, without www."""
    host = re.sub(r"^[a-z]+://", "", str(cite).strip().lower()).split("/")[0].split("?")[0].split(":")[0]
    return host[4:] if host.startswith("www.") else host


def is_own(client, cite):
    """True when a cited URL is on the client's own domain or one of its subdomains."""
    own, host = domain_of(client["domain"]), domain_of(cite)
    return bool(own) and (host == own or host.endswith("." + own))


def live_engines():
    return [e for e in ENGINES if engine_mode(e) == "live"]


def engines_for(client):
    """The engines a client is probed on: all six, or only the live ones for a real brand."""
    return live_engines() if client.get("live_only") else ENGINES


def mentions(client, text):
    """Which of the client's listed competitors an answer names."""
    lowered = (text or "").lower()
    return [c for c in client["competitors"] if re.search(r"\b" + re.escape(c.lower()) + r"\b", lowered)]


def classify(client_id, answer):
    """named = brand appears in the answer; cited = only its domain is a source; else absent."""
    client = CLIENTS[client_id]
    text = answer["text"]
    lowered = text.lower()
    rivals = mentions(client, text)
    for alias in client["aliases"]:
        hit = re.search(r"\b" + re.escape(alias.lower()) + r"\b", lowered)
        if hit:
            rank = None
            for line in text.splitlines():
                m = re.match(r"\s*(\d+)[.)]\s", line)
                if m and alias.lower() in line.lower():
                    rank = int(m.group(1))
            return {"status": "named", "rank": rank, "competitors": rivals, "parser": PARSER_VERSION}
    own = domain_of(client["domain"])
    in_text = own and re.search(r"(?<![a-z0-9.-])(?:[a-z0-9-]+\.)*" + re.escape(own) + r"(?![a-z0-9-])", lowered)
    if in_text or any(is_own(client, c) for c in answer.get("citations") or []):
        return {"status": "cited", "rank": None, "competitors": rivals, "parser": PARSER_VERSION}
    return {"status": "absent", "rank": None, "competitors": rivals, "parser": PARSER_VERSION}


def engine_catalogue():
    return [{"id": e["id"], "name": e["name"], "access": e["access"], "mode": engine_mode(e),
             "key_env": e.get("key_env") if e["access"] == "api" else None,
             "note": e.get("note", "")} for e in ENGINES]
