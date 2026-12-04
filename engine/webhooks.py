"""Order/job webhook delivery.

When an order (or queue job) with a callback_url reaches a terminal
status, we POST a JSON payload {order_id, status, kind, detail} to it.
Every delivery also carries a unique `event_id` and a unix `ts` inside
the signed body, so receivers can dedupe retries and reject replayed
deliveries whose ts is stale.
Delivery runs on a background thread with 3 retries and exponential
backoff; failures are logged and NEVER block or fail the order flow.

Signing (Phase 4): when the order snapshotted a webhook secret (the
normal case — sessions return a `whsec_…` secret at creation), the
delivery carries `X-Fragment-Signature: sha256=<hex>` — HMAC-SHA256 of
the raw request body keyed with that secret. Orders created before
session secrets existed have none and are delivered unsigned.
Receivers verify with the SDKs' verify_webhook_signature() helper.
"""

import hashlib
import hmac
import secrets as _secrets
import ipaddress
import json
import socket
import threading
import time
import urllib.request
from urllib.parse import urlparse

RETRY_DELAYS_S = (1.0, 4.0, 16.0)  # wait before attempts 2 and 3 (+ jitter-free)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: a callback must answer at the exact URL given,
    never bounce the delivery to another (possibly internal) host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def validate_callback_url(url):
    """SSRF guard for user-supplied webhook URLs. https only, and the
    host must resolve exclusively to public IPs (no loopback, RFC1918,
    link-local / cloud-metadata, reserved or multicast addresses)."""
    try:
        u = urlparse(url or "")
    except Exception:
        return False
    if u.scheme != "https" or not u.hostname:
        return False
    try:
        infos = socket.getaddrinfo(u.hostname, 443,
                                   proto=socket.IPPROTO_TCP)
    except Exception:
        return False
    if not infos:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            return False
    return True


def sign(body_bytes, secret):
    """The X-Fragment-Signature header value for a raw body."""
    mac = hmac.new(secret.encode(), body_bytes, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


def _deliver(url, payload, secret=None):
    if not validate_callback_url(url):
        print(f"[webhook] refused unsafe callback_url {url!r} for "
              f"{payload.get('order_id')}", flush=True)
        return False
    body = json.dumps(payload).encode()
    signature = sign(body, secret) if secret else None
    for attempt in range(3):
        if attempt:
            time.sleep(RETRY_DELAYS_S[attempt - 1])
        try:
            req = urllib.request.Request(url, data=body, method="POST")
            req.add_header("Content-Type", "application/json")
            req.add_header("User-Agent", "FragmentAPI-Webhook/1.0")
            if signature:
                req.add_header("X-Fragment-Signature", signature)
            with _OPENER.open(req, timeout=10) as resp:
                resp.read()
            print(f"[webhook] delivered {payload.get('order_id')} "
                  f"status={payload.get('status')} -> {url} "
                  f"(attempt {attempt + 1})", flush=True)
            return True
        except Exception as e:
            print(f"[webhook] attempt {attempt + 1} failed for "
                  f"{payload.get('order_id')} -> {url}: "
                  f"{str(e)[:160]}", flush=True)
    print(f"[webhook] giving up on {payload.get('order_id')} -> {url}",
          flush=True)
    return False


def fire(url, payload, secret=None):
    """Queue an asynchronous webhook delivery. Returns immediately.
    Pass the order's webhook secret to sign the delivery. The payload
    gains a unique event_id and a unix ts here (inside the signed
    body) so every call site is replay-protected the same way; the
    delivery retries inside _deliver reuse the same event_id."""
    if not url:
        return
    payload = dict(payload)
    payload.setdefault("event_id", "evt_" + _secrets.token_hex(8))
    payload.setdefault("ts", int(time.time()))
    t = threading.Thread(target=_deliver, args=(url, payload, secret),
                         daemon=True)
    t.start()
