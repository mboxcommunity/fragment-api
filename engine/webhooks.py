"""Order/job webhook delivery.

When an order (or queue job) with a callback_url reaches a terminal
status, we POST a JSON payload {order_id, status, kind, detail} to it.
Delivery runs on a background thread with 3 retries and exponential
backoff; failures are logged and NEVER block or fail the order flow.

Signing (Phase 4): when the order belongs to an API key, the delivery
carries `X-Fragment-Signature: sha256=<hex>` — HMAC-SHA256 of the raw
request body keyed with that key's webhook_secret. Keyless orders
have no secret and are delivered unsigned. Receivers verify with the
SDKs' verify_webhook_signature() helper.
"""

import hashlib
import hmac
import json
import threading
import time
import urllib.request

RETRY_DELAYS_S = (1.0, 4.0, 16.0)  # wait before attempts 2 and 3 (+ jitter-free)


def sign(body_bytes, secret):
    """The X-Fragment-Signature header value for a raw body."""
    mac = hmac.new(secret.encode(), body_bytes, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


def _deliver(url, payload, secret=None):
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
            with urllib.request.urlopen(req, timeout=10) as resp:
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
    Pass the order's API-key webhook secret to sign the delivery."""
    if not url:
        return
    t = threading.Thread(target=_deliver, args=(url, payload, secret),
                         daemon=True)
    t.start()
