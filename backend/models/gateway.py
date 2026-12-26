"""Provider-neutral chat client.

Talks to any OpenAI-compatible /chat/completions endpoint: Ollama, vLLM, TGI, Groq,
Together and so on for the open-source agent models, and the engine APIs that expose
the same contract. Returns None on any failure so callers fall back to rules.
"""
import json
import os
import re
import time

import httpx

AGENT_BASE_URL = os.environ.get("AGENT_LLM_BASE_URL", "http://localhost:11434/v1")
AGENT_API_KEY = os.environ.get("AGENT_LLM_API_KEY", "not-needed")
_state = {"model": os.environ.get("AGENT_LLM_MODEL", "llama3.3:70b"), "reachable": None}


def chat(base_url, model, messages, api_key="", timeout=60.0, temperature=0.2, extra=None):
    """One OpenAI-compatible chat call. `extra` carries provider options such as web search; if the
    provider refuses the request, it is retried once with only the model and the messages."""
    try:
        url = base_url.rstrip("/") + "/chat/completions"
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        payload = {"model": model, "messages": messages, **(extra or {})}
        if "search" not in model:   # search models take no temperature
            payload["temperature"] = temperature
        r = httpx.post(url, headers=headers, json=payload, timeout=timeout)
        bare = False
        if r.status_code == 400 and len(payload) > 2:
            bare = True
            r = httpx.post(url, headers=headers, json={"model": model, "messages": messages}, timeout=timeout)
        r.raise_for_status()
        body = r.json()
        message = body["choices"][0]["message"]
        # `bare` tells the caller the provider options (web search among them) were not applied.
        return {"text": message.get("content") or "", "citations": _citations(body, message), "bare": bare}
    except Exception as exc:  # network, auth, schema: all mean "not available"
        return {"error": f"{type(exc).__name__}: {exc}"[:200]}


def gemini_grounded(model, messages, api_key, timeout=30.0):
    """Gemini through its own API with Google Search grounding, which the OpenAI-compatible
    endpoint does not offer. Sources come back as redirect links titled with the site's domain."""
    try:
        system = " ".join(m["content"] for m in messages if m["role"] == "system")
        r = httpx.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                       headers={"x-goog-api-key": api_key}, timeout=timeout,
                       json={"systemInstruction": {"parts": [{"text": system}]},
                             "contents": [{"role": "user", "parts": [{"text": m["content"]}]}
                                          for m in messages if m["role"] == "user"],
                             "tools": [{"google_search": {}}]})
        r.raise_for_status()
        cand = r.json()["candidates"][0]
        text = "".join(p.get("text", "") for p in cand.get("content", {}).get("parts", []))
        cites = []
        for chunk in (cand.get("groundingMetadata") or {}).get("groundingChunks") or []:
            web = chunk.get("web") or {}
            title = (web.get("title") or "").strip().lower()
            cite = title if re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", title) else web.get("uri")
            if cite and cite not in cites:
                cites.append(cite)
        return {"text": text, "citations": cites[:12]}
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"[:200]}


def _citations(body, message):
    """Source URLs, wherever this provider puts them: a citations list, search results or annotations."""
    found = [c if isinstance(c, str) else (c or {}).get("url") for c in body.get("citations") or []]
    found += [(r or {}).get("url") for r in body.get("search_results") or []]
    for note in message.get("annotations") or []:
        if isinstance(note, dict) and note.get("type") == "url_citation":
            found.append((note.get("url_citation") or note).get("url"))
    seen = []
    for url in found:
        if isinstance(url, str) and url and url not in seen:
            seen.append(url)
    return seen[:12]


def agent_status(refresh=False):
    """Is the open-source agent model endpoint up, and does it have the selected model?"""
    stale = time.time() - _state.get("at", 0) > 30  # a refresh re-checks at most every 30 seconds
    if _state["reachable"] is None or (refresh and stale):
        _state["at"] = time.time()
        try:
            r = httpx.get(AGENT_BASE_URL.rstrip("/") + "/models", timeout=1.5,
                          headers={"Authorization": f"Bearer {AGENT_API_KEY}"})
            r.raise_for_status()
            _state["available"] = [m.get("id") for m in r.json().get("data", [])]
            _state["reachable"] = True
        except Exception:
            _state["available"] = []
            _state["reachable"] = False
    live = _state["reachable"] and _state["model"] in _state["available"]
    return {"base_url": AGENT_BASE_URL, "model": _state["model"], "reachable": _state["reachable"],
            "available": _state["available"], "live": bool(live),
            "hosted": not AGENT_BASE_URL.startswith(("http://localhost", "http://127.0.0.1"))}


def set_agent_model(model):
    _state["model"] = model
    return agent_status()


# Preferred model per task. The gateway uses it when the model server has it, else the selected model.
TASK_ROUTES = {"classify": "qwen3:32b", "extract": "qwen3:32b", "diagnose": "deepseek-r1:32b",
               "draft": "llama3.3:70b", "converse": "llama3.3:70b"}


def model_for(task=None):
    """The model a task will run on, or None when the rules fallback applies."""
    st = agent_status()
    if not st["reachable"]:
        return None
    for candidate in (TASK_ROUTES.get(task), _state["model"]):
        if candidate in st["available"]:
            return candidate
    return None


def routes():
    return [{"task": t, "preferred": m, "using": model_for(t) or "rules fallback"} for t, m in TASK_ROUTES.items()]


def agent_chat(system, user, task=None, timeout=90.0):
    """Returns text from the routed open-source model, or None to trigger the rules fallback."""
    model = model_for(task)
    if not model:
        return None
    out = chat(AGENT_BASE_URL, model,
               [{"role": "system", "content": system}, {"role": "user", "content": user}],
               api_key=AGENT_API_KEY, timeout=timeout)
    _state["last_error"] = out.get("error")
    return out.get("text")


def fallback_reason(task=None):
    """Why a task ran on rules: no model to call, or a model call that failed or was unusable."""
    if not model_for(task):
        return "no agent model connected"
    return "model call failed: " + _state["last_error"] if _state.get("last_error") else "model output was not usable"


def agent_json(system, user, task=None):
    text = agent_chat(system + " Reply with one JSON object and nothing else.", user, task=task)
    if not text:
        return None
    match = re.search(r"\{.*\}", text, re.S)
    try:
        return json.loads(match.group(0)) if match else None
    except json.JSONDecodeError:
        return None
