"""Order store + fee accrual ledger (sqlite3, stdlib only).

Order lifecycle: created -> prepared -> submitted -> processing ->
success | failed | ambiguous. An `ambiguous` order is NEVER re-paid;
it is reconciled by id (standing rule from every public implementation).

Fees: our Fragment API fee is 0.01%. In the
local-signing design the fee travels as a leg inside the customer's own
signed transaction, so the ledger is an accounting record + audit trail,
not a debt: each successful order records fee_amount actually paid.

Phase 4 additions:
- audit_log: append-only record of every order/queue lifecycle event
  (customer_id, session_id, event, order_id/job id, fee and cost
  amounts, created_at). Written from the store's own transition
  methods so no lifecycle change can slip past it.
- usage_daily: per-customer daily request counters, bumped by the
  API layer for every authenticated request (internal visibility).
- Orders and queue jobs snapshot their session's webhook_secret at
  creation, so terminal-status webhooks can be HMAC-signed even
  after the (in-memory) session itself is gone.
"""

import json
import sqlite3

import secrets_crypto


def _dec(d):
    """Decrypt a row dict's webhook_secret in place (no-op when the
    value is legacy plaintext or no master key is configured)."""
    if d and d.get("webhook_secret"):
        try:
            d["webhook_secret"] = secrets_crypto.decrypt(d["webhook_secret"])
        except Exception:
            pass
    return d
import threading
import time
import uuid

FEE_PERCENT = 0.01  # our service fee (owner 2026-11-29)

# Terminal order statuses: once reached, an order's status NEVER
# changes again (idempotency guard — reconciling the same order twice
# must not move it or double-count its fee).
TERMINAL_STATUSES = ("success", "failed", "ambiguous")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id            TEXT PRIMARY KEY,
    idempotency_key TEXT,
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
    updated_at    REAL NOT NULL,
    UNIQUE(customer_id, idempotency_key)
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
CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT NOT NULL,
    session_id  TEXT,
    event       TEXT NOT NULL,            -- order.created, order.success, …
    order_id    TEXT,                     -- order id or queue job id
    fee_amount  INTEGER,                  -- smallest unit, when known
    cost_amount INTEGER,
    currency    TEXT,
    detail      TEXT,                     -- status / error code, short
    created_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS usage_daily (
    day         TEXT NOT NULL,            -- YYYY-MM-DD (UTC)
    customer_id TEXT NOT NULL,
    session_id  TEXT NOT NULL DEFAULT '',
    requests    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, customer_id, session_id)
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
            # Phase 4 migration: session attribution + webhook-secret
            # snapshot on orders/jobs; session id on the fee ledger.
            if "session_id" not in cols:
                self.db.execute(
                    "ALTER TABLE orders ADD COLUMN session_id TEXT")
            if "webhook_secret" not in cols:
                self.db.execute(
                    "ALTER TABLE orders ADD COLUMN webhook_secret TEXT")
            # Security migration (2026-12-04, audit #7): encrypt any
            # legacy plaintext webhook secrets in place. Runs only
            # when a master key is configured; values already carrying
            # the enc:v1: prefix are skipped by encrypt() itself.
            if secrets_crypto.enabled():
                for _tbl in ("orders", "queue_jobs"):
                    _tcols = [r[1] for r in self.db.execute(
                        "PRAGMA table_info(" + _tbl + ")").fetchall()]
                    if "webhook_secret" not in _tcols:
                        continue
                    for _rid, _sec in self.db.execute(
                            "SELECT id, webhook_secret FROM " + _tbl +
                            " WHERE webhook_secret IS NOT NULL").fetchall():
                        _enc = secrets_crypto.encrypt(_sec)
                        if _enc != _sec:
                            self.db.execute(
                                "UPDATE " + _tbl +
                                " SET webhook_secret=? WHERE id=?",
                                (_enc, _rid))
                self.db.commit()
            # Security migration (2026-12-04): idempotency keys are
            # scoped per customer. DBs created earlier carry a GLOBAL
            # unique constraint on idempotency_key (one customer could
            # read/block another's order by reusing a key). Rebuild the
            # table with UNIQUE(customer_id, idempotency_key). Existing
            # keys are globally unique today, so the copy cannot clash.
            _osql = self.db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table'"
                " AND name='orders'").fetchone()
            if _osql and "idempotency_key TEXT UNIQUE" in (_osql[0] or ""):
                _cols = [r[1] for r in self.db.execute(
                    "PRAGMA table_info(orders)").fetchall()]
                _defs = ", ".join(
                    '"' + c + '"' for c in _cols)
                # Build the new table from the old definition, swapping
                # only the constraint, then copy rows across.
                _new_sql = _osql[0].replace(
                    "CREATE TABLE orders", "CREATE TABLE orders_new", 1)
                _new_sql = _new_sql.replace(
                    "idempotency_key TEXT UNIQUE", "idempotency_key TEXT")
                _new_sql = _new_sql.rstrip().rstrip(");") +                     ", UNIQUE(customer_id, idempotency_key));"
                self.db.execute(_new_sql)
                self.db.execute(
                    "INSERT INTO orders_new (" + _defs + ") SELECT "
                    + _defs + " FROM orders")
                self.db.execute("DROP TABLE orders")
                self.db.execute(
                    "ALTER TABLE orders_new RENAME TO orders")
                self.db.commit()
            jcols = [r[1] for r in self.db.execute(
                "PRAGMA table_info(queue_jobs)").fetchall()]
            if "session_id" not in jcols:
                self.db.execute(
                    "ALTER TABLE queue_jobs ADD COLUMN session_id TEXT")
            if "webhook_secret" not in jcols:
                self.db.execute(
                    "ALTER TABLE queue_jobs"
                    " ADD COLUMN webhook_secret TEXT")
            fcols = [r[1] for r in self.db.execute(
                "PRAGMA table_info(fee_ledger)").fetchall()]
            if "session_id" not in fcols:
                self.db.execute(
                    "ALTER TABLE fee_ledger ADD COLUMN session_id TEXT")
            self.db.commit()

    # ---------- audit + usage metering ----------
    def _audit_locked(self, customer_id, event, order_id=None,
                      session_id=None, fee_amount=None, cost_amount=None,
                      currency=None, detail=None):
        self.db.execute(
            "INSERT INTO audit_log (customer_id, session_id, event,"
            " order_id, fee_amount, cost_amount, currency, detail,"
            " created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (customer_id, session_id, event, order_id, fee_amount,
             cost_amount, currency, detail, time.time()))

    def audit(self, customer_id, event, **kw):
        with self._lock:
            self._audit_locked(customer_id, event, **kw)
            self.db.commit()

    def bump_usage(self, customer_id, session_id=None):
        """One authenticated API request against today's counter."""
        day = time.strftime("%Y-%m-%d", time.gmtime())
        with self._lock:
            self.db.execute(
                "INSERT INTO usage_daily (day, customer_id, session_id,"
                " requests) VALUES (?,?,?,1) ON CONFLICT(day, customer_id,"
                " session_id) DO UPDATE SET requests=requests+1",
                (day, customer_id, session_id or ""))
            self.db.commit()

    def usage_summary(self, customer_id):
        """Requests (today + last 30 days), order counts by status and
        total fees paid, for one customer. Internal/admin visibility —
        there is no public usage endpoint."""
        today = time.strftime("%Y-%m-%d", time.gmtime())
        since = time.time() - 30 * 86400
        with self._lock:
            req_today = self.db.execute(
                "SELECT COALESCE(SUM(requests),0) FROM usage_daily"
                " WHERE customer_id=? AND day=?",
                (customer_id, today)).fetchone()[0]
            req_30d = self.db.execute(
                "SELECT COALESCE(SUM(requests),0) FROM usage_daily"
                " WHERE customer_id=? AND day>=?",
                (customer_id,
                 time.strftime("%Y-%m-%d", time.gmtime(since)))).fetchone()[0]
            by_status = {}
            for status, n in self.db.execute(
                    "SELECT status, COUNT(*) FROM orders"
                    " WHERE customer_id=? GROUP BY status",
                    (customer_id,)).fetchall():
                by_status[status] = n
            fees = {}
            for currency, total in self.db.execute(
                    "SELECT currency, SUM(fee_amount) FROM fee_ledger"
                    " WHERE customer_id=? GROUP BY currency",
                    (customer_id,)).fetchall():
                fees[currency] = total
        return {"requests_today": int(req_today),
                "requests_30d": int(req_30d),
                "orders_by_status": by_status,
                "orders_total": sum(by_status.values()),
                "fees_paid": fees}

    def admin_stats(self):
        """Cross-customer aggregates for the owner's stats page.
        Read-only; served only through the admin-key gated route
        (there is no public usage endpoint). Customer ids are the
        HMAC-derived pub_ ids — no cookie material exists here."""
        with self._lock:
            by_status = {}
            for status, n in self.db.execute(
                    "SELECT status, COUNT(*) FROM orders"
                    " GROUP BY status").fetchall():
                by_status[status] = n
            customers = []
            for cid, n, first, last in self.db.execute(
                    "SELECT customer_id, COUNT(*), MIN(created_at),"
                    " MAX(created_at) FROM orders"
                    " GROUP BY customer_id"
                    " ORDER BY MAX(created_at) DESC").fetchall():
                succ = self.db.execute(
                    "SELECT COUNT(*) FROM orders WHERE customer_id=?"
                    " AND status='success'", (cid,)).fetchone()[0]
                reqs = self.db.execute(
                    "SELECT COALESCE(SUM(requests),0) FROM usage_daily"
                    " WHERE customer_id=?", (cid,)).fetchone()[0]
                customers.append({
                    "customer_id": cid, "orders": n,
                    "successes": succ, "requests": int(reqs),
                    "first_seen": first, "last_seen": last})
            known = {c["customer_id"] for c in customers}
            for cid, reqs, last_day in self.db.execute(
                    "SELECT customer_id, SUM(requests), MAX(day)"
                    " FROM usage_daily GROUP BY customer_id").fetchall():
                if cid not in known:
                    customers.append({
                        "customer_id": cid, "orders": 0, "successes": 0,
                        "requests": int(reqs), "first_seen": None,
                        "last_seen": None, "last_day": last_day})
            days = []
            for day, reqs, custs, sessions in self.db.execute(
                    "SELECT day, SUM(requests),"
                    " COUNT(DISTINCT customer_id),"
                    " COUNT(DISTINCT session_id) FROM usage_daily"
                    " GROUP BY day ORDER BY day DESC LIMIT 14").fetchall():
                days.append({"day": day, "requests": int(reqs),
                             "customers": custs, "sessions": sessions})
            fees = {}
            for currency, total, n in self.db.execute(
                    "SELECT currency, SUM(fee_amount), COUNT(*)"
                    " FROM fee_ledger GROUP BY currency").fetchall():
                fees[currency] = {"total": total, "entries": n}
            recent = []
            for row in self.db.execute(
                    "SELECT id, customer_id, product, currency, status,"
                    " cost_amount, fee_amount, created_at FROM orders"
                    " ORDER BY created_at DESC LIMIT 10").fetchall():
                recent.append({
                    "id": row[0], "customer_id": row[1],
                    "product": row[2], "currency": row[3],
                    "status": row[4], "cost_amount": row[5],
                    "fee_amount": row[6], "created_at": row[7]})
        return {"orders_total": sum(by_status.values()),
                "orders_by_status": by_status,
                "customers": customers, "days": days,
                "fees_booked": fees, "recent_orders": recent}

    def create(self, customer_id, product, username, currency,
               payment_method, amount=None, months=None,
               idempotency_key=None, callback_url=None, detail=None,
               session_id=None, webhook_secret=None):
        with self._lock:
            if idempotency_key:
                row = self.db.execute(
                    "SELECT * FROM orders WHERE idempotency_key=?"
                    " AND customer_id=?",
                    (idempotency_key, customer_id)).fetchone()
                if row:
                    return _dec(dict(row)), False
            oid = "ord_" + uuid.uuid4().hex[:20]
            now = time.time()
            self.db.execute(
                "INSERT INTO orders (id, idempotency_key, customer_id,"
                " product, amount, months, username, currency,"
                " payment_method, status, callback_url, detail_json,"
                " session_id, webhook_secret, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (oid, idempotency_key, customer_id, product, amount, months,
                 username, currency, payment_method, "created",
                 callback_url,
                 json.dumps(detail) if detail is not None else None,
                 session_id, secrets_crypto.encrypt(webhook_secret),
                 now, now))
            self._audit_locked(customer_id, "order.created", order_id=oid,
                               session_id=session_id, currency=currency,
                               detail=product)
            self.db.commit()
            return self._get_locked(oid), True

    # ---------- queue jobs ----------
    def create_job(self, customer_id, items, callback_url=None,
                   session_id=None, webhook_secret=None):
        with self._lock:
            jid = "que_" + uuid.uuid4().hex[:20]
            now = time.time()
            self.db.execute(
                "INSERT INTO queue_jobs (id, customer_id, status,"
                " items_json, callback_url, session_id, webhook_secret,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (jid, customer_id, "queued", json.dumps(items),
                 callback_url, session_id,
                 secrets_crypto.encrypt(webhook_secret), now, now))
            self._audit_locked(customer_id, "queue.created", order_id=jid,
                               session_id=session_id,
                               detail=f"{len(items)} items")
            self.db.commit()
            return self._get_job_locked(jid)

    def _get_job_locked(self, jid):
        row = self.db.execute("SELECT * FROM queue_jobs WHERE id=?",
                              (jid,)).fetchone()
        return _dec(dict(row)) if row else None

    def get_job(self, jid):
        with self._lock:
            return self._get_job_locked(jid)

    def update_job(self, jid, **fields):
        with self._lock:
            before = self._get_job_locked(jid)
            fields["updated_at"] = time.time()
            cols = ", ".join(f"{k}=?" for k in fields)
            self.db.execute(f"UPDATE queue_jobs SET {cols} WHERE id=?",
                            (*fields.values(), jid))
            job = self._get_job_locked(jid)
            if job and before and fields.get("status") \
                    and fields["status"] != before["status"] \
                    and fields["status"] in ("completed", "failed"):
                self._audit_locked(
                    job["customer_id"], "queue." + fields["status"],
                    order_id=jid, session_id=job.get("session_id"),
                    detail=job.get("error"))
            self.db.commit()
            return job

    def next_queued_job(self):
        """Oldest queued job (FIFO), or None."""
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM queue_jobs WHERE status='queued'"
                " ORDER BY created_at ASC LIMIT 1").fetchone()
            return _dec(dict(row)) if row else None

    def count_active_jobs(self, customer_id):
        """Non-terminal queue jobs for a customer (queue-overload
        guard input for the API layer)."""
        with self._lock:
            return self.db.execute(
                "SELECT COUNT(*) FROM queue_jobs WHERE customer_id=?"
                " AND status IN ('queued', 'processing')",
                (customer_id,)).fetchone()[0]

    def interrupted_jobs(self):
        """Non-terminal queue jobs (queued/processing). At server
        startup every one of them has lost its in-memory session
        binding, so the caller fails them as QUEUE_INTERRUPTED."""
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM queue_jobs WHERE status IN"
                " ('queued','processing') ORDER BY created_at ASC"
            ).fetchall()
            return [_dec(dict(r)) for r in rows]

    def inflight_orders(self):
        """Orders in a post-broadcast in-flight state ('submitted' /
        'processing'). At server startup every one of them belongs
        to a previous, dead process: the startup sweep runs before
        the new process accepts any traffic, and 'submitted' /
        'processing' are only ever entered synchronously inside a
        submit request that process was handling. Their broadcast
        may or may not have landed and the confirm outcome is
        unknowable, so the caller moves them to 'ambiguous' (never
        auto-retried; reconciled by order id + on-chain history).
        'created' and 'prepared' orders are NOT included: no
        broadcast has been attempted for them, and both states are
        safely recoverable as-is (a prepared order can still be
        submitted after a restart)."""
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM orders WHERE status IN"
                " ('submitted','processing') ORDER BY created_at ASC"
            ).fetchall()
            return [_dec(dict(r)) for r in rows]

    def _get_locked(self, oid):
        row = self.db.execute("SELECT * FROM orders WHERE id=?",
                              (oid,)).fetchone()
        return _dec(dict(row)) if row else None

    def get(self, oid):
        with self._lock:
            return self._get_locked(oid)

    def update(self, oid, **fields):
        with self._lock:
            before = self._get_locked(oid)
            # Idempotency guard: a terminal status is final. A repeat
            # reconciliation (or any stray transition attempt) leaves
            # the order exactly as it is.
            if before and before["status"] in TERMINAL_STATUSES \
                    and fields.get("status") \
                    and fields["status"] != before["status"]:
                return before
            fields["updated_at"] = time.time()
            cols = ", ".join(f"{k}=?" for k in fields)
            self.db.execute(f"UPDATE orders SET {cols} WHERE id=?",
                            (*fields.values(), oid))
            order = self._get_locked(oid)
            # Audit every lifecycle transition (status change). The
            # audit row is written in the same transaction as the
            # transition itself — append-only, never updated.
            if order and before and fields.get("status") \
                    and fields["status"] != before["status"]:
                self._audit_locked(
                    order["customer_id"], "order." + fields["status"],
                    order_id=oid, session_id=order.get("session_id"),
                    fee_amount=order.get("fee_amount"),
                    cost_amount=order.get("cost_amount"),
                    currency=order.get("currency"),
                    detail=order.get("error"))
            self.db.commit()
            return order

    def set_prepared(self, oid, req_id, payment, cost_amount=None,
                     fee_amount=None):
        # USDT orders pass cost/fee explicitly: their cost is the
        # jetton amount inside the payload (the message amount is
        # attached TON) and their fee is ledger-accrued, so neither
        # can be derived from the message list here.
        if cost_amount is None:
            cost_amount = sum(int(m.get("amount") or 0)
                              for m in payment.get("messages", [])
                              if m.get("role") == "fragment")
        if fee_amount is None:
            fee_amount = sum(int(m.get("amount") or 0)
                             for m in payment.get("messages", [])
                             if m.get("role") == "fee")
        return self.update(oid, req_id=req_id, status="prepared",
                           payment_json=json.dumps(payment),
                           cost_amount=cost_amount,
                           fee_amount=fee_amount)

    def mark_success(self, oid):
        with self._lock:
            before = self._get_locked(oid)
        order = self.update(oid, status="success")
        # Fee is booked exactly once: only when THIS call transitioned
        # the order into success. A repeat mark_success (e.g. a second
        # reconciliation of the same order/tx) inserts nothing.
        if order and order["status"] == "success" \
                and order["fee_amount"] \
                and (not before or before["status"] != "success"):
            with self._lock:
                self.db.execute(
                    "INSERT INTO fee_ledger (order_id, customer_id,"
                    " currency, fee_amount, session_id, created_at)"
                    " VALUES (?,?,?,?,?,?)",
                    (oid, order["customer_id"], order["currency"],
                     order["fee_amount"], order.get("session_id"),
                     time.time()))
                self.db.commit()
        return order

    def list_orders(self, customer_id, limit=50, offset=0):
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM orders WHERE customer_id=? ORDER BY"
                " created_at DESC LIMIT ? OFFSET ?",
                (customer_id, limit, offset)).fetchall()
            return [_dec(dict(r)) for r in rows]
