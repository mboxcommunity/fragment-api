"""Protection layer — upstream-facing guards shared by the Fragment
client and the order service (Phase 4, owner spec 2026-11-29).

- Flood guards (enforced in api/server.py): FLOOD_PER_IP_PER_HOUR and
  FLOOD_PER_CUSTOMER_PER_HOUR requests per hour -> 429
  RATE_LIMIT_EXCEEDED.
- UPSTREAM_TIMEOUT_S: every Fragment call times out here instead of
  hanging.
- CircuitBreaker, PER POOL (BREAKERS["purchase"] / BREAKERS["read"],
  both fronting fragment.com): failures are tracked per class —
  rate_limited (HTTP 429), server_error (HTTP 5xx), timeout
  (network/timeout). After BREAKER_FAILURE_THRESHOLD consecutive
  failures the breaker OPENS for BREAKER_COOLDOWN_S; a 429's
  Retry-After raises the cooldown to max(configured, Retry-After).
  While open, calls in that pool fail fast with FragmentUnavailable;
  readers serve stale cache or 503. The pools are independent: the
  read breaker opening never blocks purchase prepare/confirm, and
  vice versa. After the cooldown the breaker is HALF-OPEN and admits
  up to BREAKER_HALF_OPEN_PROBES probe calls: a probe success closes
  it, a probe failure re-opens it. Breakers wrap Fragment calls ONLY —
  chain reads (tonapi) used for reconciliation are never blocked;
  those use CHAIN_READ_ATTEMPTS retries with exponential backoff
  (CHAIN_READ_BACKOFF_S base) instead.
- UpstreamGuard: per-customer concurrency in two ISOLATED lanes —
  purchases get a RESERVED pool (PURCHASE_CONCURRENCY_PER_CUSTOMER)
  that read/search traffic can never consume; reads get their own
  pool (READ_CONCURRENCY_PER_CUSTOMER). Excess calls wait up to
  CONCURRENCY_WAIT_S for a slot, then raise BusyError (the API layer
  maps it to 429 CONCURRENCY_LIMIT).
- TTLCache: small in-process cache (marketplace search/detail,
  price snapshot) so floods don't translate 1:1 into upstream calls.
"""

import threading
import time
from contextlib import contextmanager

# ---------- named constants (the one place to tune) ----------
FLOOD_PER_IP_PER_HOUR = 1000
FLOOD_PER_CUSTOMER_PER_HOUR = 1000
UPSTREAM_TIMEOUT_S = 20
SEARCH_CACHE_TTL_S = 30
PRICE_CACHE_TTL_S = 15
PURCHASE_CONCURRENCY_PER_CUSTOMER = 4
READ_CONCURRENCY_PER_CUSTOMER = 8
CONCURRENCY_WAIT_S = 5
BREAKER_FAILURE_THRESHOLD = 5
BREAKER_COOLDOWN_S = 60
BREAKER_HALF_OPEN_PROBES = 1
# Chain reads (tonapi) used by reconciliation: retry with backoff.
CHAIN_READ_ATTEMPTS = 3
CHAIN_READ_BACKOFF_S = 0.5  # doubles per retry: 0.5s, 1.0s
# Queue overload: max non-terminal jobs per customer (plus the
# per-job item cap enforced by the API layer).
MAX_ACTIVE_JOBS_PER_CUSTOMER = 5


class FragmentUnavailable(Exception):
    """The Fragment circuit breaker is open (fail-fast, no upstream
    call was made). Maps to 503 FRAGMENT_UNAVAILABLE at the API."""

    code = "FRAGMENT_UNAVAILABLE"

    def __init__(self, message="fragment upstream unavailable"):
        super().__init__(message)
        self.message = message


class BusyError(Exception):
    """Per-customer concurrency cap reached in a lane. Maps to
    429 CONCURRENCY_LIMIT at the API."""

    code = "CONCURRENCY_LIMIT"

    def __init__(self, message="too many concurrent requests"):
        super().__init__(message)
        self.message = message


# ---------- circuit breaker ----------
class CircuitBreaker:
    """Per-upstream breaker with per-class failure counters."""

    def __init__(self, name, threshold=BREAKER_FAILURE_THRESHOLD,
                 cooldown_s=BREAKER_COOLDOWN_S):
        self.name = name
        self.threshold = threshold
        self.base_cooldown_s = cooldown_s
        self._lock = threading.Lock()
        self._state = "closed"          # closed | open | half_open
        self._consecutive = 0
        self._counts = {"rate_limited": 0, "server_error": 0,
                        "timeout": 0}
        self._opened_at = 0.0
        self._cooldown_s = cooldown_s   # effective (Retry-After aware)
        self._probes_in_flight = 0

    # -- state helpers --
    def _refresh_locked(self):
        if self._state == "open" and \
                time.time() - self._opened_at >= self._cooldown_s:
            self._state = "half_open"
            self._probes_in_flight = 0

    def is_open(self):
        """True while calls should fail fast / serve stale."""
        with self._lock:
            self._refresh_locked()
            return self._state == "open"

    def status(self):
        with self._lock:
            self._refresh_locked()
            return {"name": self.name, "state": self._state,
                    "consecutive_failures": self._consecutive,
                    "failures_by_class": dict(self._counts),
                    "cooldown_s": self._cooldown_s}

    # -- call gating --
    def acquire(self):
        """Permit one upstream call. Returns True when this call is a
        half-open probe. Raises FragmentUnavailable while open (or
        when all probe slots are busy)."""
        with self._lock:
            self._refresh_locked()
            if self._state == "open":
                raise FragmentUnavailable(
                    f"{self.name} circuit open; retry after cooldown")
            if self._state == "half_open":
                if self._probes_in_flight >= BREAKER_HALF_OPEN_PROBES:
                    raise FragmentUnavailable(
                        f"{self.name} circuit half-open; probe in flight")
                self._probes_in_flight += 1
                return True
            return False

    def record_success(self, probe=False):
        with self._lock:
            if probe:
                self._probes_in_flight = max(
                    0, self._probes_in_flight - 1)
                self._state = "closed"
            self._consecutive = 0

    def record_failure(self, kind, probe=False, retry_after=None):
        """kind: rate_limited | server_error | timeout."""
        with self._lock:
            if kind in self._counts:
                self._counts[kind] += 1
            self._consecutive += 1
            if probe:
                self._probes_in_flight = max(
                    0, self._probes_in_flight - 1)
                self._open_locked(retry_after)
            elif self._consecutive >= self.threshold:
                self._open_locked(retry_after)

    def abandon(self, probe=False):
        """Neutral outcome (e.g. a client-side 4xx): releases a probe
        slot without touching the failure counters."""
        with self._lock:
            if probe:
                self._probes_in_flight = max(
                    0, self._probes_in_flight - 1)

    def _open_locked(self, retry_after=None):
        self._state = "open"
        self._opened_at = time.time()
        self._cooldown_s = self.base_cooldown_s
        if retry_after:
            self._cooldown_s = max(self._cooldown_s, float(retry_after))


# One breaker per pool: the read/search breaker opening must never
# block purchases, and the purchase breaker opening must never block
# reads (owner verification point 3, 2026-11-29).
BREAKERS = {
    "purchase": CircuitBreaker("fragment.com:purchase"),
    "read": CircuitBreaker("fragment.com:read"),
}


def breaker_for(lane):
    return BREAKERS[lane]


# ---------- per-customer concurrency (split lanes) ----------
class UpstreamGuard:
    """Per-customer in-flight upstream caps, split by lane so search
    traffic can never consume the reserved purchase pool."""

    LANE_LIMITS = {"purchase": PURCHASE_CONCURRENCY_PER_CUSTOMER,
                   "read": READ_CONCURRENCY_PER_CUSTOMER}

    def __init__(self):
        self._lock = threading.Lock()
        self._sems = {}

    def _sem(self, lane, customer_id):
        key = (lane, customer_id or "anon")
        with self._lock:
            sem = self._sems.get(key)
            if sem is None:
                sem = threading.Semaphore(self.LANE_LIMITS[lane])
                self._sems[key] = sem
            return sem

    @contextmanager
    def slot(self, customer_id, lane):
        sem = self._sem(lane, customer_id)
        if not sem.acquire(timeout=CONCURRENCY_WAIT_S):
            raise BusyError(
                f"{lane} concurrency limit reached for this customer")
        try:
            yield
        finally:
            sem.release()


UPSTREAM_GUARD = UpstreamGuard()


# ---------- tiny TTL cache ----------
class TTLCache:
    def __init__(self, ttl_s):
        self.ttl_s = ttl_s
        self._lock = threading.Lock()
        self._data = {}

    def get(self, key):
        """Fresh value or None."""
        with self._lock:
            hit = self._data.get(key)
            if hit and time.time() < hit[1]:
                return hit[0]
            return None

    def get_stale(self, key):
        """Last stored value regardless of expiry, or None."""
        with self._lock:
            hit = self._data.get(key)
            return hit[0] if hit else None

    def put(self, key, value):
        with self._lock:
            self._data[key] = (value, time.time() + self.ttl_s)
