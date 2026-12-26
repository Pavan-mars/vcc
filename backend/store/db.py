"""Operational store: weeks, probe runs, briefs, conversations and leads per client.

Held in memory while the process runs and saved to durable storage by store/snapshot.py after
every change. Stored probe runs keep the raw answer text and sources, so they double as the
evidence store.
"""
from ..config import BASELINE_WEEK, CLIENTS, DEFAULT_BRAND


STATE = {}
PER_CLIENT = {"week": lambda c: BASELINE_WEEK, "crm": lambda c: c["crm"], "leads": lambda c: [],
              "shipped": lambda c: [], "briefs": lambda c: [], "changes": lambda c: [],
              "scores": lambda c: {},   # week -> share of answer, frozen once the week has passed
              "qseq": lambda c: max([int(q["id"][1:]) for q in c["questions"]] or [0]),
              "discovery": lambda c: None,   # the latest question-discovery result
              "missed": lambda c: None,      # live calls of the latest run that returned no answer
              "reviews": lambda c: [], "backlog": lambda c: [], "sitecheck": lambda c: None}       # a person's verdict on an answer, beside the classifier's


def ensure_client(cid):
    for key, default in PER_CLIENT.items():
        STATE.setdefault(key, {}).setdefault(cid, default(CLIENTS[cid]))


def reset():
    epoch = STATE.get("epoch", 0) + 1   # a run started before the reset must not commit after it
    brand = STATE.get("brand") or dict(DEFAULT_BRAND)   # agency branding survives a demo reset
    STATE.clear()
    STATE.update({"runs": {}, "sessions": {}, "seq": 0, "epoch": epoch, "running": {}, "brand": brand})
    for cid in CLIENTS:
        ensure_client(cid)


def next_id(prefix):
    STATE["seq"] += 1
    return f"{prefix}{STATE['seq']}"
