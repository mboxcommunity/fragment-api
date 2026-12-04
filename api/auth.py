"""Sessions (+ retired API keys) for our Fragment API.

Trust model (current):
- Keyless public access is the ONLY public mode. The public customer
  id is derived from the caller's own Fragment cookie
  (pub_<sha256(stel_ssid)[:16]>), so a session can only ever act on
  the account its cookies belong to. Session creation is rate-limited
  per cookie and per IP (see RateLimiter in server.py).
- A session binds the customer id to the customer's Fragment cookies +
  TON account object (derived by their SDK locally). Cookies live in
  server MEMORY only (never on disk), TTL-bound.
- Each session gets a webhook_secret at creation, returned once in
  the session response. Webhook deliveries for that session's orders
  are HMAC-SHA256 signed with it (X-Fragment-Signature).
- API keys are RETIRED from the public surface (owner decision
  2026-11-29): session creation presenting an mfrag_ key is rejected
  with API_KEYS_RETIRED. The KeyStore below remains for internal /
  historical records only; nothing in the public API authenticates
  with it any more.
- Planned hardening (documented, not yet built): replace the cookie
  session with the ton_proof challenge flow (research doc (c)),
  so the session is cryptographically bound to the signing wallet.
"""

import hashlib

try:
    import secrets_crypto
except ImportError:  # standalone use outside the API server
    import os as _os
    import sys as _sys
    _sys.path.insert(0, _os.path.join(_os.path.dirname(__file__), "..", "engine"))
    import secrets_crypto
import secrets
import sqlite3
import threading
import time
import uuid

SESSION_TTL_S = 24 * 3600

_SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
    key_hash   TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    label      TEXT,
    active     INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL
);
"""


def _hash(key):
    return hashlib.sha256(key.encode()).hexdigest()


def _new_secret():
    return "whsec_" + secrets.token_hex(24)


class KeyStore:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        self.db.executescript(_SCHEMA)
        # Phase 4 migration: stable key_id, display prefix, per-key
        # webhook secret. Pre-existing keys (e.g. the owner pilot key)
        # get a key_id + webhook secret backfilled on first open so
        # their orders can be signed too; the key itself is untouched.
        cols = [r[1] for r in self.db.execute(
            "PRAGMA table_info(api_keys)").fetchall()]
        with self._lock:
            if "key_id" not in cols:
                self.db.execute(
                    "ALTER TABLE api_keys ADD COLUMN key_id TEXT")
            if "prefix" not in cols:
                self.db.execute(
                    "ALTER TABLE api_keys ADD COLUMN prefix TEXT")
            if "webhook_secret" not in cols:
                self.db.execute(
                    "ALTER TABLE api_keys ADD COLUMN webhook_secret TEXT")
            rows = self.db.execute(
                "SELECT key_hash FROM api_keys WHERE key_id IS NULL"
                " OR webhook_secret IS NULL").fetchall()
            for (kh,) in rows:
                self.db.execute(
                    "UPDATE api_keys SET key_id=COALESCE(key_id,?),"
                    " webhook_secret=COALESCE(webhook_secret,?)"
                    " WHERE key_hash=?",
                    ("key_" + uuid.uuid4().hex[:16], secrets_crypto.encrypt(_new_secret()), kh))
            # Audit #7: encrypt legacy plaintext webhook secrets.
            if secrets_crypto.enabled():
                for _kh, _sec in self.db.execute(
                        "SELECT key_hash, webhook_secret FROM api_keys"
                        " WHERE webhook_secret IS NOT NULL").fetchall():
                    _enc = secrets_crypto.encrypt(_sec)
                    if _enc != _sec:
                        self.db.execute(
                            "UPDATE api_keys SET webhook_secret" "=" "?" " WHERE key_hash=?",
                            (_enc, _kh))
            self.db.commit()

    def issue(self, customer_id, label=""):  # noqa: C901
        """Issue a key. Returns (raw_key, key_id, webhook_secret);
        the raw key and secret are shown to the caller ONCE."""
        key = "mfrag_" + secrets.token_hex(20)
        key_id = "key_" + uuid.uuid4().hex[:16]
        secret = _new_secret()
        with self._lock:
            self.db.execute(
                "INSERT INTO api_keys (key_hash, customer_id, label,"
                " created_at, key_id, prefix, webhook_secret)"
                " VALUES (?,?,?,?,?,?,?)",
                (_hash(key), customer_id, label, time.time(), key_id,
                 key[:14], secrets_crypto.encrypt(secret)))
            self.db.commit()
        return key, key_id, secret

    def lookup(self, key):
        if not key:
            return None
        with self._lock:
            row = self.db.execute(
                "SELECT customer_id FROM api_keys WHERE key_hash=? AND active=1",
                (_hash(key),)).fetchone()
        return row[0] if row else None

    def lookup_full(self, key):
        """-> {customer_id, key_id, webhook_secret} or None."""
        if not key:
            return None
        with self._lock:
            row = self.db.execute(
                "SELECT customer_id, key_id, webhook_secret FROM api_keys"
                " WHERE key_hash=? AND active=1",
                (_hash(key),)).fetchone()
        if not row:
            return None
        return {"customer_id": row[0], "key_id": row[1],
                "webhook_secret": secrets_crypto.decrypt(row[2])}

    def webhook_secret_for(self, key_id):
        """Signing secret for a key id (None for keyless/unknown)."""
        if not key_id:
            return None
        with self._lock:
            row = self.db.execute(
                "SELECT webhook_secret FROM api_keys WHERE key_id=?",
                (key_id,)).fetchone()
        return secrets_crypto.decrypt(row[0]) if row else None

    def rotate_webhook_secret(self, key_id):
        """Replace a key's webhook secret; returns the new secret."""
        secret = _new_secret()
        with self._lock:
            cur = self.db.execute(
                "UPDATE api_keys SET webhook_secret=? WHERE key_id=?",
                (secrets_crypto.encrypt(secret), key_id))
            self.db.commit()
        return secret if cur.rowcount else None

    def revoke(self, key):
        with self._lock:
            self.db.execute("UPDATE api_keys SET active=0 WHERE key_hash=?",
                            (_hash(key),))
            self.db.commit()


class RateLimiter:
    """In-memory sliding-window limiter (per key). Used to bound
    keyless session creation per cookie-hash and per client IP."""

    def __init__(self, limit, window_s):
        self.limit = limit
        self.window = window_s
        self._hits = {}
        self._lock = threading.Lock()

    def allow(self, key):
        now = time.time()
        with self._lock:
            if len(self._hits) > 4096:
                # Evict keys whose hits all aged out; without this the
                # dict grows forever (one entry per distinct key ever
                # seen — a slow memory leak under spoofed IPs).
                self._hits = {
                    k: [t for t in v if now - t < self.window]
                    for k, v in self._hits.items()}
                self._hits = {k: v for k, v in self._hits.items() if v}
            hits = [t for t in self._hits.get(key, [])
                    if now - t < self.window]
            if len(hits) >= self.limit:
                self._hits[key] = hits
                return False
            hits.append(now)
            self._hits[key] = hits
            return True


class SessionStore:
    """In-memory sessions: token -> {customer_id, cookies, account,
    session_id, webhook_secret, exp}. The webhook_secret is generated
    per session and returned to the caller once, at creation."""

    def __init__(self):
        self._sessions = {}

    def create(self, customer_id, cookies, account):
        token = secrets.token_hex(32)
        session = {
            "customer_id": customer_id,
            "cookies": dict(cookies),
            "account": dict(account),
            "session_id": "ses_" + secrets.token_hex(10),
            "webhook_secret": _new_secret(),
            "exp": time.time() + SESSION_TTL_S,
        }
        self._sessions[token] = session
        return token, session

    def get(self, token):
        s = self._sessions.get(token)
        if not s:
            return None
        if s["exp"] < time.time():
            del self._sessions[token]
            return None
        return s

    def revoke(self, token):
        self._sessions.pop(token, None)
