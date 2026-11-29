"""API keys + sessions for our Fragment API.

Trust model (v1):
- Customers receive an API key out-of-band (admin-issued after manual
  verification). Keys are stored SHA-256 hashed only.
- A session binds an API key to the customer's Fragment cookies +
  TON account object (derived by their SDK locally). Cookies live in
  server MEMORY only (never on disk), TTL-bound.
- Planned hardening (documented, not yet built): replace the API-key +
  cookie session with the ton_proof challenge flow (research doc (c)),
  so the session is cryptographically bound to the signing wallet.
"""

import hashlib
import secrets
import sqlite3
import threading
import time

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


class KeyStore:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        self.db.executescript(_SCHEMA)
        self.db.commit()

    def issue(self, customer_id, label=""):
        key = "mfrag_" + secrets.token_hex(20)
        with self._lock:
            self.db.execute(
                "INSERT INTO api_keys (key_hash, customer_id, label, created_at)"
                " VALUES (?,?,?,?)",
                (_hash(key), customer_id, label, time.time()))
            self.db.commit()
        return key  # shown once

    def lookup(self, key):
        if not key:
            return None
        with self._lock:
            row = self.db.execute(
                "SELECT customer_id FROM api_keys WHERE key_hash=? AND active=1",
                (_hash(key),)).fetchone()
        return row[0] if row else None

    def revoke(self, key):
        with self._lock:
            self.db.execute("UPDATE api_keys SET active=0 WHERE key_hash=?",
                            (_hash(key),))
            self.db.commit()


class SessionStore:
    """In-memory sessions: token -> {customer_id, cookies, account, exp}."""

    def __init__(self):
        self._sessions = {}

    def create(self, customer_id, cookies, account):
        token = secrets.token_hex(32)
        self._sessions[token] = {
            "customer_id": customer_id,
            "cookies": dict(cookies),
            "account": dict(account),
            "exp": time.time() + SESSION_TTL_S,
        }
        return token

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
