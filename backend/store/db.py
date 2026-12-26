"""Operational store: weeks, probe runs, briefs, conversations and leads per client.

In memory for the prototype; the target is PostgreSQL with a client id on every row.
Stored probe runs keep the raw answer text and sources, so they double as the evidence store.
"""
from ..config import BASELINE_WEEK, CLIENTS


STATE = {}
PER_CLIENT = {"week": lambda c: BASELINE_WEEK, "crm": lambda c: c["crm"], "leads": lambda c: [],
              "shipped": lambda c: [], "briefs": lambda c: [], "changes": lambda c: []}


def ensure_client(cid):
    for key, default in PER_CLIENT.items():
        STATE.setdefault(key, {}).setdefault(cid, default(CLIENTS[cid]))


def reset():
    STATE.clear()
    STATE.update({"runs": {}, "sessions": {}, "seq": 0})
    for cid in CLIENTS:
        ensure_client(cid)


def next_id(prefix):
    STATE["seq"] += 1
    return f"{prefix}{STATE['seq']}"
