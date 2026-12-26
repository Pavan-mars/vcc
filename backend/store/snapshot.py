"""Saves the in-memory store to durable storage and loads it back.

The store is split into small keys: one per client, per user, per weekly run, per conversation,
per audit event, and one per client for each kind of record (leads, briefs and so on). Only keys
whose content changed are written, so two server instances working on different things do not
overwrite each other. A change is committed with save(strict=True): if another instance has
written since this one last read, nothing is written, this one reloads, and the caller runs its
change again on the fresh state. Callers hold the service lock around load, save and their own
changes to the store.
"""
import hashlib
import json

from ..config import CLIENTS
from ..connectors import engines
from . import audit, db, persist
from .db import STATE

_saved = {}            # key -> content hash of what is in durable storage
_local = {"version": -1}
USERS = {}             # username -> record; owned by the sign-in module, stored here
SECRETS = {}           # server-side secrets such as the session signing key

PER_CLIENT_KEYS = ("week", "crm", "leads", "shipped", "briefs", "changes", "scores", "qseq", "discovery", "missed",
                   "reviews", "backlog", "sitecheck")
AUDIT_KEEP = audit.KEEP


def _dump():
    out = {"meta": {"seq": STATE["seq"], "epoch": STATE["epoch"], "brand": STATE["brand"],
                    "order": list(CLIENTS)},
           "secrets": SECRETS, "fixes": sorted(list(f) for f in engines.FIXES)}
    for cid, client in CLIENTS.items():
        out["client:" + cid] = client
        for key in PER_CLIENT_KEYS:
            value = STATE[key].get(cid)
            if key == "scores":   # week numbers are integers in memory and strings in JSON
                value = {str(w): s for w, s in (value or {}).items()}
            out[f"state:{key}:{cid}"] = value
    for name, user in USERS.items():
        out["user:" + name] = user
    for (cid, week), probes in STATE["runs"].items():
        out[f"run:{cid}:{week}"] = probes
    for (cid, sid), value in STATE["sessions"].items():
        out[f"session:{cid}:{sid}"] = value
    for event in audit.EVENTS[:AUDIT_KEEP]:
        out["audit:" + event["id"]] = event
    return {k: json.dumps(v, separators=(",", ":")) for k, v in out.items()}


_PREFIXES = ("client:", "user:", "run:", "session:", "audit:")


def _known(key):
    """True when this version of the code writes keys of this kind, and so may delete one."""
    if key.startswith("state:"):
        return key.split(":", 2)[1] in PER_CLIENT_KEYS
    return key in ("meta", "secrets", "fixes") or key.startswith(_PREFIXES)


def save(strict=False):
    """Write whatever changed since the last save. Safe to call after every request.

    Returns False only in strict mode, when another instance wrote first: nothing was written, the
    store was reloaded, and the caller should make its change again."""
    if not persist.enabled():
        return True
    texts = _dump()
    hashes = {k: hashlib.sha1(t.encode()).hexdigest() for k, t in texts.items()}
    changed = {k: texts[k] for k in texts if _saved.get(k) != hashes[k]}
    # Only records of a kind this version writes are removed when they are no longer in memory.
    # A key it does not know was written by a newer version running beside it (a new per-client
    # record, say) and is left alone, so an older instance cannot erase a newer one's data.
    gone = [k for k in _saved if k not in texts and _known(k)]
    if not changed and not gone:
        return True
    found, new_version = persist.write(changed, gone, expect=_local["version"] if strict else None)
    if new_version is None:
        load()   # another instance wrote first: drop this change and start from what is stored
        return False
    if found != _local["version"]:
        load()   # another instance wrote since this one last read: merge its records in
        return True
    _local["version"] = new_version
    for key in gone:
        _saved.pop(key, None)
    _saved.update({k: hashes[k] for k in changed})
    return True


def load():
    """Replace the in-memory store with what is in durable storage. False when nothing is stored yet."""
    if not persist.enabled():
        return False
    raw = {k: v for k, v in persist.read_all().items() if not k.startswith(persist.CLAIM)}
    if "meta" not in raw:
        return False
    data = {k: json.loads(v) for k, v in raw.items() if k != persist.VERSION_KEY}
    meta = data["meta"]

    def group(prefix):
        return {k[len(prefix):]: v for k, v in data.items() if k.startswith(prefix)}

    clients = group("client:")
    order = [c for c in meta.get("order", []) if c in clients] + [c for c in clients if c not in meta.get("order", [])]
    CLIENTS.clear()
    CLIENTS.update({cid: clients[cid] for cid in order})
    USERS.clear()
    USERS.update(group("user:"))
    SECRETS.clear()
    SECRETS.update(data.get("secrets", {}))
    audit.EVENTS[:] = sorted(group("audit:").values(), key=lambda e: -e["ts"])
    engines.FIXES.clear()
    engines.FIXES.update(tuple(f) for f in data.get("fixes", []))
    running, epoch = STATE.get("running") or {}, max(STATE.get("epoch", 0), meta.get("epoch", 0))
    STATE.clear()
    STATE.update({"runs": {}, "sessions": {}, "seq": meta.get("seq", 0), "epoch": epoch,
                  "running": running, "brand": meta.get("brand") or dict(db.DEFAULT_BRAND)})
    for key in PER_CLIENT_KEYS:
        STATE[key] = {}
        for cid, value in group(f"state:{key}:").items():
            if cid not in CLIENTS:
                continue
            if key == "scores":
                value = {int(w): s for w, s in (value or {}).items()}
            STATE[key][cid] = value
    for key, probes in group("run:").items():
        cid, week = key.rsplit(":", 1)
        if cid in CLIENTS:
            STATE["runs"][(cid, int(week))] = probes
    for key, value in group("session:").items():
        cid, sid = key.split(":", 1)
        if cid in CLIENTS:
            STATE["sessions"][(cid, sid)] = value
    for cid in CLIENTS:
        db.ensure_client(cid)
    _saved.clear()
    _saved.update({k: hashlib.sha1(v.encode()).hexdigest() for k, v in raw.items() if k != persist.VERSION_KEY})
    _local["version"] = int(raw.get(persist.VERSION_KEY, 0))
    return True


def sync():
    """Reload when another process has written since this one last read or wrote."""
    if persist.enabled() and persist.version() != _local["version"]:
        load()
