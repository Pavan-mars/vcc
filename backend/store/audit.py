"""Audit and telemetry: who or which agent did what, when, and with which model.

Saved with the rest of the store; the latest 2,000 events are kept.
"""
import time
import uuid

EVENTS = []
KEEP = 2000


def log(client, layer, actor, action, detail="", model=None):
    EVENTS.insert(0, {"id": uuid.uuid4().hex[:16], "ts": time.time(), "seq": len(EVENTS) + 1,
                      "at": time.strftime("%d %b %H:%M:%S"), "client": client,
                      "layer": layer, "actor": actor, "action": action, "detail": detail, "model": model})
    del EVENTS[KEEP:]   # the list in memory is held to the same limit as the saved one


def recent(client, limit=200):
    return [e for e in EVENTS if e["client"] in (client, None)][:limit]


def reset():
    EVENTS.clear()
