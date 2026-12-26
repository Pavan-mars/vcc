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


def chat(base_url, model, messages, api_key="", timeout=60.0, temperature=0.2):
    try:
        r = httpx.post(
            base_url.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
            json={"model": model, "messages": messages, "temperature": temperature},
            timeout=timeout,
        )
        r.raise_for_status()
        body = r.json()
        return {"text": body["choices"][0]["message"]["content"],
                "citations": body.get("citations") or []}
    except Exception as exc:  # network, auth, schema: all mean "not available"
        return {"error": f"{type(exc).__name__}: {exc}"[:200]}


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
            "available": _state["available"], "live": bool(live)}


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
