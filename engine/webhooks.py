"""Order/job webhook delivery.

When an order (or queue job) with a callback_url reaches a terminal
status, we POST a JSON payload {order_id, status, kind, detail} to it.
Delivery runs on a background thread with 3 retries and exponential
backoff; failures are logged and NEVER block or fail the order flow.
"""

import json
import threading
import time
import urllib.request

RETRY_DELAYS_S = (1.0, 4.0, 16.0)  # wait before attempts 2 and 3 (+ jitter-free)


def _deliver(url, payload):
    body = json.dumps(payload).encode()
    for attempt in range(3):
        if attempt:
            time.sleep(RETRY_DELAYS_S[attempt - 1])
        try:
            req = urllib.request.Request(url, data=body, method="POST")
            req.add_header("Content-Type", "application/json")
            req.add_header("User-Agent", "FragmentAPI-Webhook/1.0")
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


def fire(url, payload):
    """Queue an asynchronous webhook delivery. Returns immediately."""
    if not url:
        return
    t = threading.Thread(target=_deliver, args=(url, payload),
                         daemon=True)
    t.start()
