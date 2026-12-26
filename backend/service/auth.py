"""Sign-in: users with a role, salted password hashes and signed session cookies.

Roles: admin (everything, including users and the demo reset), strategist (all client work) and
client (read-only, limited to one client). The first admin comes from AEO_ADMIN_USER and
AEO_ADMIN_PASSWORD; when no password is set, one is generated and written to the local .env file.
"""
import base64
import hashlib
import hmac
import os
import secrets
import time

from ..config import ROOT
from ..store import persist
from ..store.snapshot import SECRETS, USERS

ROLES = ("admin", "strategist", "client")
COOKIE = "aeo_session"
SESSION_SECONDS = 12 * 3600
_failures = {}   # (username, caller address) -> times of recent failed sign-ins
_state = {"configured": True}


def _hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000).hex()


def set_user(username, password, role, name=None, client=None):
    salt = secrets.token_hex(16)
    USERS[username] = {"username": username, "name": name or username, "role": role, "client": client,
                       "salt": salt, "hash": _hash(password, salt)}
    return public(USERS[username])


def public(user):
    return {k: user.get(k) for k in ("username", "name", "role", "client")}


def seed_admin():
    """Make sure an admin exists. The environment is the source of truth for its password."""
    username = os.environ.get("AEO_ADMIN_USER", "admin")
    password = os.environ.get("AEO_ADMIN_PASSWORD")
    if password:
        current = USERS.get(username)
        if not current or current["hash"] != _hash(password, current["salt"]):
            set_user(username, password, "admin", name=(current or {}).get("name") or "MARS delivery lead")
        return
    if any(u["role"] == "admin" for u in USERS.values()):
        return
    if not persist.durable():
        # A generated password could not be recorded anywhere an operator can read, and each
        # instance would make its own. Sign-in stays off until AEO_ADMIN_PASSWORD is set.
        _state["configured"] = False
        print("[auth] No AEO_ADMIN_PASSWORD is set and storage is temporary: sign-in is disabled.")
        return
    password = secrets.token_urlsafe(12)
    set_user(username, password, "admin", name="MARS delivery lead")
    try:   # record the generated password where the operator can read it; never printed
        with open(ROOT / ".env", "a", encoding="utf-8") as fh:
            fh.write(f"\nAEO_ADMIN_USER={username}\nAEO_ADMIN_PASSWORD={password}\n")
        print(f"[auth] Created admin user '{username}'. Its generated password is in .env")
    except OSError:
        print("[auth] Created an admin user with a generated password that could not be recorded. "
              "Set AEO_ADMIN_PASSWORD and restart.")


def configured():
    return _state["configured"]


def _secret():
    """The key that signs session cookies. The environment wins, so every instance agrees: AEO_SECRET,
    or a key derived from the admin password. Otherwise one is generated and kept in storage."""
    if os.environ.get("AEO_SECRET"):
        return os.environ["AEO_SECRET"].encode()
    if os.environ.get("AEO_ADMIN_PASSWORD"):
        if "derived" not in _state:   # derived once: this runs on every request
            _state["derived"] = hashlib.pbkdf2_hmac("sha256", os.environ["AEO_ADMIN_PASSWORD"].encode(),
                                                    b"aeo-session-key", 100_000)
        return _state["derived"]
    if "session" not in SECRETS:
        SECRETS["session"] = secrets.token_hex(32)
    return SECRETS["session"].encode()


def sign(text):
    """A keyed digest of some text: used for links that must not be guessable."""
    return hmac.new(_secret(), text.encode(), hashlib.sha256).hexdigest()


def same(a, b):
    try:
        return hmac.compare_digest(a.encode(), b.encode())
    except (AttributeError, UnicodeError):
        return False


def issue(username):
    body = f"{username}|{int(time.time()) + SESSION_SECONDS}"
    sig = hmac.new(_secret(), body.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{body}|{sig}".encode()).decode()


def user_for(token):
    """The signed-in user for a session cookie, or None."""
    try:
        username, expires, sig = base64.urlsafe_b64decode(token.encode()).decode().rsplit("|", 2)
    except Exception:
        return None
    good = hmac.new(_secret(), f"{username}|{expires}".encode(), hashlib.sha256).hexdigest()
    try:
        if not hmac.compare_digest(sig.encode(), good.encode()) or int(expires) < time.time():
            return None
    except ValueError:
        return None
    return USERS.get(username)


def locked_out(username, caller=""):
    """Five failures in five minutes block further tries for that user from that address only, so
    someone guessing passwords cannot lock the real user out from elsewhere."""
    now = time.time()
    for key in [k for k, times in _failures.items() if not times or now - times[-1] > 300]:
        del _failures[key]   # forget stale entries so the table cannot grow without bound
    return len([t for t in _failures.get((username, caller), []) if now - t < 300]) >= 5


def check(username, password, caller=""):
    """The user when the password is right. Records a failure otherwise."""
    user = USERS.get(username)
    # Hash even for an unknown user so the response time does not reveal which names exist.
    salt = user["salt"] if user else "00" * 16
    ok = hmac.compare_digest(_hash(password, salt), user["hash"] if user else "")
    if not ok:
        if len(_failures) < 10_000:
            _failures.setdefault((username, caller), []).append(time.time())
        return None
    _failures.pop((username, caller), None)
    return user
