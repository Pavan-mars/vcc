"""Durable key-value storage behind the in-memory store.

SQLite by default (a file under data/), or PostgreSQL when DATABASE_URL is set. Values are JSON
text. Every write bumps a version counter, so another process serving the same database can tell
that its in-memory copy is stale and reload.
"""
import os
import sqlite3
import threading
from pathlib import Path

from ..config import ROOT

_lock = threading.Lock()
VERSION_KEY = "_version"


def enabled():
    return os.environ.get("AEO_PERSIST", "1") != "0"


def backend():
    url = os.environ.get("DATABASE_URL", "")
    return "postgres" if url.startswith(("postgres://", "postgresql://")) else "sqlite"


def location():
    """Where the data lives, without credentials, for the platform screen."""
    if backend() == "postgres":
        return "PostgreSQL (DATABASE_URL)"
    return "SQLite file " + _sqlite_path()


def durable():
    """False when the file sits on storage the host throws away (a serverless /tmp)."""
    return backend() == "postgres" or not os.environ.get("VERCEL")


def _sqlite_path():
    explicit = os.environ.get("AEO_DB_PATH")
    if explicit:
        return explicit
    return "/tmp/aeo.db" if os.environ.get("VERCEL") else str(ROOT / "data" / "aeo.db")


def _connect():
    if backend() == "postgres":
        import psycopg  # imported here so SQLite deployments do not load the driver
        return psycopg.connect(os.environ["DATABASE_URL"])
    path = _sqlite_path()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(path, timeout=10, isolation_level=None)   # transactions are opened explicitly


def _begin_write(conn):
    """Open a transaction that holds the write lock, so read-version-then-write is atomic across processes."""
    if backend() == "postgres":
        _run(conn, "SELECT pg_advisory_xact_lock(727274)")
    else:
        conn.execute("BEGIN IMMEDIATE")


def _run(conn, sql, params=()):
    cur = conn.cursor()
    cur.execute(sql.replace("?", "%s") if backend() == "postgres" else sql, params)
    return cur


def _init(conn):
    _run(conn, "CREATE TABLE IF NOT EXISTS aeo_kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)")


def read_all():
    """Every stored key and its JSON text."""
    with _lock:
        conn = _connect()
        try:
            _init(conn)
            rows = _run(conn, "SELECT k, v FROM aeo_kv").fetchall()
            conn.commit()
            return dict(rows)
        finally:
            conn.close()


def version():
    with _lock:
        conn = _connect()
        try:
            _init(conn)
            row = _run(conn, "SELECT v FROM aeo_kv WHERE k = ?", (VERSION_KEY,)).fetchone()
            conn.commit()
            return int(row[0]) if row else 0
        finally:
            conn.close()


def write(upserts, deletes=()):
    """Store the changed keys and remove the vanished ones in one transaction.

    Returns (version found, new version). A found version other than the caller's own means another
    process wrote in between, and the caller should reload after this write.
    """
    with _lock:
        conn = _connect()
        try:
            _init(conn)
            conn.commit()
            _begin_write(conn)
            row = _run(conn, "SELECT v FROM aeo_kv WHERE k = ?", (VERSION_KEY,)).fetchone()
            found = int(row[0]) if row else 0
            new_version = found + 1
            for key, value in {**upserts, VERSION_KEY: str(new_version)}.items():
                _run(conn, "INSERT INTO aeo_kv (k, v) VALUES (?, ?) "
                           "ON CONFLICT (k) DO UPDATE SET v = excluded.v", (key, value))
            for key in deletes:
                _run(conn, "DELETE FROM aeo_kv WHERE k = ?", (key,))
            conn.commit()
            return found, new_version
        finally:
            conn.close()
