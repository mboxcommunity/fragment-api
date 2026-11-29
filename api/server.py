"""Fragment API — REST server (stdlib only).

Hosts the local-signing Fragment API designed in ../SPEC.md:
  GET  /health
  GET  /api/v1/prices                 (house session; 503 if unconfigured)
  GET  /api/v1/commission/rates
  POST /api/v1/session                {api_key, cookies, account} -> token
  POST /api/v1/stars/buy              Bearer session -> {order, payment}
  POST /api/v1/premium/buy            Bearer session -> {order, payment}
  POST /api/v1/premium/check-eligibility
  POST /api/v1/orders/{id}/submit     {boc} -> final order
  GET  /api/v1/orders/{id}
  GET  /api/v1/orders

Envelope: {success: true, ...} | {success: false, error: {error_code,
message}} — the shape public Fragment-API clients already expect.
Run: FRAGMENT_API_DB=./api.db FRAGMENT_ORDERS_DB=./orders.db \
     FRAGMENT_FEE_WALLET=UQ… python3 server.py   (port $PORT or 8796)
"""

import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

from auth import KeyStore, SessionStore                 # noqa: E402
from fragment_client import FragmentClient, FragmentError  # noqa: E402
from orders import OrderStore, FEE_PERCENT              # noqa: E402
from service import FragmentService, ServiceError       # noqa: E402

KEYS = KeyStore(os.environ.get("FRAGMENT_API_DB", "api.db"))
ORDERS = OrderStore(os.environ.get("FRAGMENT_ORDERS_DB", "orders.db"))
SESSIONS = SessionStore()
SERVICE = FragmentService(
    ORDERS,
    fee_wallet=os.environ.get("FRAGMENT_FEE_WALLET", ""),
    fee_percent=FEE_PERCENT)

HOUSE_COOKIES = None
if os.environ.get("FRAGMENT_HOUSE_COOKIES"):
    try:
        HOUSE_COOKIES = json.loads(os.environ["FRAGMENT_HOUSE_COOKIES"])
    except ValueError:
        HOUSE_COOKIES = None


def ok(**fields):
    return {"success": True, **fields}


def err(code, message=""):
    return {"success": False, "error": {"error_code": code,
                                        "message": message}}


def public_order(order):
    if not order:
        return None
    out = {k: order[k] for k in ("id", "product", "amount", "months",
                                 "username", "currency", "status",
                                 "fee_amount", "cost_amount", "error")
           if k in order}
    if order.get("payment_json") and order["status"] == "prepared":
        out["payment"] = json.loads(order["payment_json"])
    return out


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # ---------- plumbing ----------
    def log_message(self, *a):
        pass

    def _send(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n == 0:
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}

    def _session(self):
        auth = self.headers.get("Authorization") or ""
        if auth.startswith("Bearer "):
            return SESSIONS.get(auth[7:])
        return None

    # ---------- routes ----------
    def do_GET(self):
        try:
            if self.path == "/health":
                return self._send(200, ok(status="up"))
            if self.path == "/api/v1/commission/rates":
                return self._send(200, ok(
                    kyc_percent=FEE_PERCENT, no_kyc=None,
                    note="KYC only. Fee is a ceiling: it may decrease "
                         "with volume, never increase."))
            if self.path == "/api/v1/prices":
                return self._prices()
            m = re.fullmatch(r"/api/v1/orders/([A-Za-z0-9_]+)", self.path)
            if m:
                s = self._session()
                if not s:
                    return self._send(401, err("UNAUTHORIZED"))
                order = SERVICE.get_order(s["customer_id"], m.group(1))
                return self._send(200, ok(order=public_order(order)))
            if self.path == "/api/v1/orders":
                s = self._session()
                if not s:
                    return self._send(401, err("UNAUTHORIZED"))
                rows = SERVICE.list_orders(s["customer_id"])
                return self._send(200, ok(
                    orders=[public_order(r) for r in rows]))
            return self._send(404, err("NOT_FOUND", self.path))
        except ServiceError as e:
            return self._send(400, err(e.code, e.message))
        except FragmentError as e:
            return self._send(502, err(e.code, e.message))

    def do_POST(self):
        try:
            if self.path == "/api/v1/session":
                return self._make_session()
            m = re.fullmatch(r"/api/v1/orders/([A-Za-z0-9_]+)/submit",
                             self.path)
            if m:
                return self._submit(m.group(1))
            if self.path in ("/api/v1/stars/buy", "/api/v1/premium/buy"):
                return self._buy(premium=self.path.startswith(
                    "/api/v1/premium"))
            if self.path == "/api/v1/premium/check-eligibility":
                return self._eligibility()
            return self._send(404, err("NOT_FOUND", self.path))
        except ServiceError as e:
            return self._send(400, err(e.code, e.message))
        except FragmentError as e:
            return self._send(502, err(e.code, e.message))

    # ---------- handlers ----------
    def _prices(self):
        if not HOUSE_COOKIES:
            return self._send(503, err(
                "PRICES_UNAVAILABLE", "house session not configured"))
        client = FragmentClient(HOUSE_COOKIES)
        out = {}
        for qty in (50, 100, 500, 1000):
            raw = client.stars_prices(qty)
            html = str(raw.get("cur_price") or "")
            text = re.sub(r"<[^>]+>", " ", html)
            m = re.search(r"([0-9]+(?:\.[0-9]+)?)", text)
            out[str(qty)] = {"ton": m.group(1) if m else None, "raw": html}
        return self._send(200, ok(stars_ton=out))

    def _make_session(self):
        body = self._body()
        customer = KEYS.lookup(body.get("api_key") or "")
        if not customer:
            return self._send(401, err("INVALID_API_KEY"))
        cookies = body.get("cookies") or {}
        account = body.get("account") or {}
        missing = [k for k in ("stel_ssid", "stel_dt", "stel_token")
                   if not cookies.get(k)]
        if missing:
            return self._send(400, err("INVALID_FRAGMENT_COOKIES",
                                       ",".join(missing)))
        if not account.get("address"):
            return self._send(400, err("INVALID_ACCOUNT",
                                       "account.address required"))
        token = SESSIONS.create(customer, cookies, account)
        return self._send(200, ok(session_token=token,
                                  customer_id=customer))

    def _buy(self, premium):
        s = self._session()
        if not s:
            return self._send(401, err("UNAUTHORIZED"))
        body = self._body()
        username = body.get("username") or ""
        if not username:
            return self._send(400, err("VALIDATION_ERROR", "username"))
        order, payment = SERVICE.create_order(
            s["customer_id"], s["cookies"], s["account"],
            "premium" if premium else "stars", username,
            currency=(body.get("currency") or "TON").upper(),
            amount=body.get("amount"), months=body.get("months"),
            idempotency_key=body.get("idempotency_key"))
        return self._send(200, ok(order=public_order(order),
                                  payment=payment))

    def _eligibility(self):
        s = self._session()
        if not s:
            return self._send(401, err("UNAUTHORIZED"))
        body = self._body()
        client = FragmentClient(s["cookies"])
        found = client.search_premium_recipient(
            body.get("username") or "", int(body.get("months") or 3))
        return self._send(200, ok(eligible=bool(found), found=found))

    def _submit(self, order_id):
        s = self._session()
        if not s:
            return self._send(401, err("UNAUTHORIZED"))
        body = self._body()
        order = SERVICE.submit_boc(s["customer_id"], s["cookies"],
                                   s["account"], order_id,
                                   body.get("boc") or "")
        return self._send(200, ok(order=public_order(order)))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8796"))
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
