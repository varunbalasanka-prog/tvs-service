"""Shared security helpers: password hashing, role ranking, signed customer links, rate limiting."""
import hashlib
import hmac
import os
import threading
import time

from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# ---------------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------------
_HASH_PREFIXES = ("scrypt:", "pbkdf2:")


def is_password_hashed(pw_val):
    return str(pw_val or "").startswith(_HASH_PREFIXES)


def hash_password(raw_pw):
    """Return a salted hash for storage. Already-hashed values are kept as-is (idempotent)."""
    s = str(raw_pw or "").strip()
    if not s:
        return ""
    if is_password_hashed(s):
        return s
    return generate_password_hash(s)


def verify_password(stored_pw, entered_pw):
    """Constant-time check against a hashed (or legacy plaintext) stored password."""
    st = str(stored_pw or "").strip()
    ent = str(entered_pw or "").strip()
    if not st or not ent:
        return False
    if is_password_hashed(st):
        try:
            return check_password_hash(st, ent)
        except Exception:
            return False
    return hmac.compare_digest(st.encode("utf-8"), ent.encode("utf-8"))


# ---------------------------------------------------------------------------
# Roles
# ---------------------------------------------------------------------------
ROLE_RANK = {
    "super_admin": 100,
    "admin": 80,
    "uploader": 60,
    "advisor": 40,
    "cce": 40,
    "user": 40,
    "technician": 20,
    "system": 0,
}


def role_rank(role):
    return ROLE_RANK.get(str(role or "").strip().lower(), 0)


# ---------------------------------------------------------------------------
# Signed customer links (/revised_booking/<id>, /tech_otp/<id>, /booking/<id>)
# ---------------------------------------------------------------------------
def _secret_bytes():
    try:
        from flask import current_app

        key = current_app.config.get("SECRET_KEY")
        if key:
            return str(key).encode("utf-8")
    except Exception:
        pass
    env_k = os.environ.get("SECRET_KEY", "").strip()
    if env_k:
        return env_k.encode("utf-8")
    key_path = os.path.join(BASE_DIR, "sql_data", ".secret_key")
    try:
        with open(key_path, "r", encoding="utf-8") as f:
            return f.read().strip().encode("utf-8")
    except Exception:
        return b"unset-secret"


def customer_link_sig(customer_id):
    """Short HMAC signature that makes a public customer link unguessable."""
    try:
        cid = int(customer_id)
    except Exception:
        return ""
    mac = hmac.new(_secret_bytes(), f"cust-link:{cid}".encode("utf-8"), hashlib.sha256).hexdigest()
    return mac[:20]


def verify_customer_link_sig(customer_id, sig):
    expected = customer_link_sig(customer_id)
    got = str(sig or "").strip()
    return bool(expected and got) and hmac.compare_digest(expected, got)


def duty_card_link_sig(customer_id, duty_token="", branch="", duty_date=""):
    """Scoped HMAC signature bound to customer_id, rotatable duty_token, branch, and duty_date."""
    try:
        cid = int(customer_id)
    except Exception:
        return ""
    tok = str(duty_token or "").strip()
    if not tok:
        return customer_link_sig(cid)
    br_k = str(branch or "").strip().lower()
    dt_k = str(duty_date or "").strip()[:10]
    payload = f"duty-card:{cid}:{tok}:{br_k}:{dt_k}".encode("utf-8")
    return hmac.new(_secret_bytes(), payload, hashlib.sha256).hexdigest()[:20]


def verify_duty_card_link_sig(customer_id, sig, duty_token="", branch="", duty_date=""):
    got = str(sig or "").strip()
    if not got:
        return False
    expected = duty_card_link_sig(customer_id, duty_token=duty_token, branch=branch, duty_date=duty_date)
    return bool(expected) and hmac.compare_digest(expected, got)


# ---------------------------------------------------------------------------
# In-memory rate limiter (per process, bounded)
# ---------------------------------------------------------------------------
class RateLimiter:
    def __init__(self, max_attempts, window_sec, max_keys=10000):
        self.max_attempts = max_attempts
        self.window_sec = window_sec
        self.max_keys = max_keys
        self._hits = {}
        self._lock = threading.Lock()

    def _prune(self, now):
        cutoff = now - self.window_sec
        dead = [k for k, v in self._hits.items() if not v or v[-1] < cutoff]
        for k in dead:
            self._hits.pop(k, None)
        if len(self._hits) > self.max_keys:
            for k in sorted(self._hits, key=lambda k: self._hits[k][-1])[: len(self._hits) - self.max_keys]:
                self._hits.pop(k, None)

    def is_blocked(self, key):
        now = time.time()
        with self._lock:
            hits = [t for t in self._hits.get(key, []) if t >= now - self.window_sec]
            self._hits[key] = hits
            return len(hits) >= self.max_attempts

    def hit(self, key):
        now = time.time()
        with self._lock:
            self._hits.setdefault(key, []).append(now)
            if len(self._hits) > self.max_keys:
                self._prune(now)

    def reset(self, key):
        with self._lock:
            self._hits.pop(key, None)


login_limiter = RateLimiter(max_attempts=8, window_sec=15 * 60)
otp_limiter = RateLimiter(max_attempts=6, window_sec=15 * 60)
