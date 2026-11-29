"""Order store + fee accrual ledger (sqlite3, stdlib only).

Order lifecycle: created -> prepared -> submitted -> processing ->
success | failed | ambiguous. An `ambiguous` order is NEVER re-paid;
it is reconciled by id (standing rule from every public implementation).

Fees: our Fragment API fee is 0.01%. In the
local-signing design the fee travels as a leg inside the customer's own
signed transaction, so the ledger is an accounting record + audit trail,
not a debt: each successful order records fee_amount actually paid.
"""

import json
import sqlite3
import threading
import time
import uuid

FEE_PERCENT = 0.01  # our service fee (owner 2026-11-29)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id            TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE,
    customer_id   TEXT NOT NULL,
    product       TEXT NOT NULL,            -- stars | premium
    amount        INTEGER,                  -- stars quantity
    months        INTEGER,                  -- premium months
    username      TEXT NOT NULL,            -- recipient
    currency      TEXT NOT NULL,            -- TON | USDT
    payment_method TEXT NOT NULL,           -- ton | usdt_ton
    status        TEXT NOT NULL DEFAULT 'created',
    req_id        TEXT,                     -- Fragment request id
    payment_json  TEXT,                     -- prepared payment request
    boc           TEXT,                     -- signed external message (audit)
    fee_amount    INTEGER DEFAULT 0,        -- smallest unit, paid in-tx
    cost_amount   INTEGER DEFAULT 0,
    callback_url  TEXT,                     -- webhook for terminal status
    error         TEXT,
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS queue_jobs (
    id            TEXT PRIMARY KEY,
    customer_id   TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'queued',  -- queued|processing|completed|failed
    items_json    TEXT NOT NULL,            -- buy intents, in order
    results_json  TEXT,                     -- per-item outcomes, in order
    callback_url  TEXT,                     -- webhook for job completion
    error         TEXT,
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS fee_ledger (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    currency    TEXT NOT NULL,
    fee_amount  INTEGER NOT NULL,
    created_at  REAL NOT NULL
);
"""


def fee_for(cost_amount, percent=FEE_PERCENT):
    """Fee in smallest units, integer math, never below 0, rounds down
    (customer's favour — cost-cover principle)."""
    if cost_amount <= 0:
        return 0
    return int(cost_amount * percent // 100)


class OrderStore:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        self.db.row_factory = sqlite3.Row
        with self._lock:
            self.db.executescript(_SCHEMA)
            # Migration for DBs created before callback_url existed.
            cols = [r[1] for r in self.db.execute(
                "PRAGMA table_info(orders)").fetchall()]
            if "callback_url" not in cols:
                self.db.execute(
                    "ALTER TABLE orders ADD COLUMN callback_url TEXT")
            # Migration: product-specific detail (marketplace slug /
            # ads account / NFT transfer target / confirm routing).
            if "detail_json" not in cols:
                self.db.execute(
                    "ALTER TABLE orders ADD COLUMN detail_json TEXT")
            self.db.commit()

    def create(self, customer_id, product, username, currency,
               payment_method, amount=None, months=None,
               idempotency_key=None, callback_url=None, detail=None):
        with self._lock:
            if idempotency_key:
                row = self.db.execute(
                    "SELECT * FROM orders WHERE idempotency_key=?",
                    (idempotency_key,)).fetchone()
                if row:
                    return dict(row), False
            oid = "ord_" + uuid.uuid4().hex[:20]
            now = time.time()
            self.db.execute(
                "INSERT INTO orders (id, idempotency_key, customer_id,"
                " product, amount, months, username, currency,"
                " payment_method, status, callback_url, detail_json,"
                " created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (oid, idempotency_key, customer_id, product, amount, months,
                 username, currency, payment_method, "created",
                 callback_url,
                 json.dumps(detail) if detail is not None else None,
                 now, now))
            self.db.commit()
            return self._get_locked(oid), True

    # ---------- queue jobs ----------
    def create_job(self, customer_id, items, callback_url=None):
        with self._lock:
            jid = "que_" + uuid.uuid4().hex[:20]
            now = time.time()
            self.db.execute(
                "INSERT INTO queue_jobs (id, customer_id, status,"
                " items_json, callback_url, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (jid, customer_id, "queued", json.dumps(items),
                 callback_url, now, now))
            self.db.commit()
            return self._get_job_locked(jid)

    def _get_job_locked(self, jid):
        row = self.db.execute("SELECT * FROM queue_jobs WHERE id=?",
                              (jid,)).fetchone()
        return dict(row) if row else None

    def get_job(self, jid):
        with self._lock:
            return self._get_job_locked(jid)

    def update_job(self, jid, **fields):
        with self._lock:
            fields["updated_at"] = time.time()
            cols = ", ".join(f"{k}=?" for k in fields)
            self.db.execute(f"UPDATE queue_jobs SET {cols} WHERE id=?",
                            (*fields.values(), jid))
            self.db.commit()
            return self._get_job_locked(jid)

    def next_queued_job(self):
        """Oldest queued job (FIFO), or None."""
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM queue_jobs WHERE status='queued'"
                " ORDER BY created_at ASC LIMIT 1").fetchone()
            return dict(row) if row else None

    def _get_locked(self, oid):
        row = self.db.execute("SELECT * FROM orders WHERE id=?",
                              (oid,)).fetchone()
        return dict(row) if row else None

    def get(self, oid):
        with self._lock:
            return self._get_locked(oid)

    def update(self, oid, **fields):
        with self._lock:
            fields["updated_at"] = time.time()
            cols = ", ".join(f"{k}=?" for k in fields)
            self.db.execute(f"UPDATE orders SET {cols} WHERE id=?",
                            (*fields.values(), oid))
            self.db.commit()
            return self._get_locked(oid)

    def set_prepared(self, oid, req_id, payment):
        return self.update(oid, req_id=req_id, status="prepared",
                           payment_json=json.dumps(payment),
                           cost_amount=sum(int(m.get("amount") or 0)
                                           for m in payment.get("messages", [])
                                           if m.get("role") == "fragment"),
                           fee_amount=sum(int(m.get("amount") or 0)
                                          for m in payment.get("messages", [])
                                          if m.get("role") == "fee"))

    def mark_success(self, oid):
        order = self.update(oid, status="success")
        if order and order["fee_amount"]:
            with self._lock:
                self.db.execute(
                    "INSERT INTO fee_ledger (order_id, customer_id,"
                    " currency, fee_amount, created_at) VALUES (?,?,?,?,?)",
                    (oid, order["customer_id"], order["currency"],
                     order["fee_amount"], time.time()))
                self.db.commit()
        return order

    def list_orders(self, customer_id, limit=50, offset=0):
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM orders WHERE customer_id=? ORDER BY"
                " created_at DESC LIMIT ? OFFSET ?",
                (customer_id, limit, offset)).fetchall()
            return [dict(r) for r in rows]
