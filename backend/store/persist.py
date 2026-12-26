"""Durable key-value storage behind the in-memory store.

SQLite by default (a file under data/), or PostgreSQL when DATABASE_URL is set. Values are JSON
text. Every write bumps a version counter, so another process serving the same database can tell
that its in-memory copy is stale and reload.
"""
import os
import sqlite3
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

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


LOCAL_HOSTS = ("", "localhost", "127.0.0.1", "::1")
CLAIM = "claim:"   # keys under this prefix are atomic claims, kept outside the saved store


def pg_options(url):
    """Connection options for PostgreSQL: a short connect timeout, and for any server that is not
    on this machine, TLS with the server certificate and host name verified. A URL that asks for
    a weaker mode (or none) is raised to verify-full against the system's trusted authorities;
    a URL that names its own root certificate keeps it. AEO_DB_SSLMODE overrides this on purpose,
    for a private network where the operator accepts an unverified connection."""
    parts = urlsplit(url)
    query = {k: v[-1] for k, v in parse_qs(parts.query).items()}
    opts = {"connect_timeout": int(os.environ.get("AEO_DB_CONNECT_TIMEOUT", "5"))}
    host = query.get("host") or parts.hostname or ""
    if host in LOCAL_HOSTS or host.startswith("/"):   # this machine, or a unix socket
        return opts
    override = os.environ.get("AEO_DB_SSLMODE")
    if override:
        opts["sslmode"] = override
        return opts
    if query.get("sslmode") not in ("verify-full", "verify-ca"):
        opts["sslmode"] = "verify-full"
    if "sslrootcert" not in query:
        opts["sslrootcert"] = _ca_bundle()
    return opts


CA_FILES = ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt",
            "/etc/ssl/cert.pem", "/etc/ssl/ca-bundle.pem")


def _ca_bundle():
    """The trusted authorities to verify the database certificate against, as a file. The driver's
    own "system" setting relies on paths compiled into its bundled TLS library, which do not exist
    on every host (a serverless runtime, for one), so a real file is named: the one this Python
    uses, a well-known system location, or the certifi bundle. "system" is the last resort."""
    import ssl
    found = [os.environ.get("SSL_CERT_FILE"), ssl.get_default_verify_paths().cafile, *CA_FILES]
    for path in found:
        if path and os.path.isfile(path):
            return path
    try:
        import certifi
        return certifi.where()
    except ImportError:
        return "system"


def _private(path, mode):
    """Owner-only permissions on a file or folder that holds credentials or client data."""
    try:
        os.chmod(path, mode)
    except OSError:
        pass   # a filesystem without permissions (or not ours to change): nothing more to do


def _connect():
    if backend() == "postgres":
        import psycopg  # imported here so SQLite deployments do not load the driver
        url = os.environ["DATABASE_URL"]
        return psycopg.connect(url, **pg_options(url))
    path = _sqlite_path()
    folder = Path(path).parent
    if not folder.exists():
        folder.mkdir(parents=True, mode=0o700)
        _private(folder, 0o700)
    new = not os.path.exists(path)
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)   # transactions are opened explicitly
    if new or not _connect.checked:
        _private(path, 0o600)
        _connect.checked = True
    return conn


_connect.checked = False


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


def write(upserts, deletes=(), expect=None):
    """Store the changed keys and remove the vanished ones in one transaction.

    Returns (version found, new version). A found version other than the caller's own means another
    process wrote in between, and the caller should reload after this write. With `expect`, nothing
    is written in that case and the new version is None: the caller reloads and tries again.
    """
    with _lock:
        conn = _connect()
        try:
            _init(conn)
            conn.commit()
            _begin_write(conn)
            row = _run(conn, "SELECT v FROM aeo_kv WHERE k = ?", (VERSION_KEY,)).fetchone()
            found = int(row[0]) if row else 0
            if expect is not None and found != expect:
                conn.rollback()
                return found, None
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


def claim(name, ttl=None):
    """Take a named claim atomically across every process on this database. True when this caller
    now holds it. A claim marked done is never given out again; an unfinished one older than `ttl`
    seconds is treated as abandoned (its holder stopped) and can be taken over."""
    if not enabled():
        return True
    key, now = CLAIM + name, time.time()
    with _lock:
        conn = _connect()
        try:
            _init(conn)
            conn.commit()
            _begin_write(conn)
            row = _run(conn, "SELECT v FROM aeo_kv WHERE k = ?", (key,)).fetchone()
            held = row is not None and (row[0] == "done" or ttl is None or now - float(row[0]) < ttl)
            if not held:
                _run(conn, "INSERT INTO aeo_kv (k, v) VALUES (?, ?) "
                           "ON CONFLICT (k) DO UPDATE SET v = excluded.v", (key, repr(now)))
            conn.commit()
            return not held
        finally:
            conn.close()


def _simple(sql, params):
    if not enabled():
        return
    with _lock:
        conn = _connect()
        try:
            _init(conn)
            _run(conn, sql, params)
            conn.commit()
        finally:
            conn.close()


def finish(name):
    """Mark a claim as completed for good."""
    _simple("UPDATE aeo_kv SET v = ? WHERE k = ?", ("done", CLAIM + name))


def release(name):
    """Give a claim back, so the work can be tried again."""
    _simple("DELETE FROM aeo_kv WHERE k = ?", (CLAIM + name,))


def clear_claims():
    _simple("DELETE FROM aeo_kv WHERE k LIKE ?", (CLAIM + "%",))
