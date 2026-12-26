"""Audit and telemetry: who or which agent did what, when, and with which model.

In memory for the prototype; the target is an append-only table.
"""
import time

EVENTS = []


def log(client, layer, actor, action, detail="", model=None):
    EVENTS.insert(0, {"seq": len(EVENTS) + 1, "at": time.strftime("%H:%M:%S"), "client": client,
                      "layer": layer, "actor": actor, "action": action, "detail": detail, "model": model})


def recent(client, limit=200):
    return [e for e in EVENTS if e["client"] in (client, None)][:limit]


def reset():
    EVENTS.clear()
