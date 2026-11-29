# Phase 5 Acceptance Test — Results

**Date:** 2026-11-29 · **Spec:** `docs/phase5-acceptance-test.md`
**Method:** isolated instance of the real `api/server.py` + `engine/` code on
this VM (port 8899, own DBs), Fragment upstream and tonapi replaced by a local
controllable stub (latency / 5xx / 429+Retry-After / drop / hang modes, per-cookie
failure cohorts), fake cookies only. **Production fragapi on the VPS was never
touched; fragment.com was never contacted.** All protection constants were the
production values (pools 4/8, guards 1,000/hr, timeout 20s, caches 30s/15s,
queue caps 5×20, breaker threshold 5) **except breaker cooldown: 6s in the test
vs 60s in production**, so recovery times scale accordingly.

## ⛔ LAUNCH GATE VERDICT: **FAIL**

One critical failure class exists — **crash recovery for in-flight orders**
(CP3 + CP4 below). Per the acceptance rule, a critical failure is not averaged
away by the 30 passing checks. Everything else in the protection layer behaved
as specified. No code was changed during testing; fixes are the owner's
decision (sketches in §5).

## Metrics (measured)

| Metric | Value |
|---|---|
| Total Requests | 2,799 (main run; +82 in the supplementary saturation run) |
| Peak Requests/sec | 25 (rig-bound — see §7B; workload is latency-bound, not CPU-bound) |
| Purchase Success Rate % | **100.0%** (70/70 purchase cycles in all success-expected phases, incl. during flood and breaker-open states) |
| Purchase Latency P50/P95/P99 | 0.505s / 0.636s / 0.944s (baseline P50 0.509s vs flood P50 0.504s — no degradation) |
| Search Rejection Rate % | 58.8% under a true saturation burst (47/80 → 429 `CONCURRENCY_LIMIT`, supplementary run); 0% during the P1 isolation flood (that flood never saturated the lane — its purpose was purchase isolation) |
| Queue Maximum Depth | 5 jobs/customer (cap; 6th → 429 `QUEUE_FULL`) |
| Peak RAM MB | 29.7 MB (RSS 30,372 KB; abort threshold was ~300 MB — never approached) |
| Peak CPU % | 3.5% (server process, sampled during flood; workload is stub-latency-bound) |
| Breaker Recovery (seconds) | 6.6s at the 6s test cooldown (production 60s → expect ~60–66s); Retry-After case: still open at +12s, recovered at +23s with RA=20s; full service recovery after flood stop: 0.9s |
| Reconciliation Accuracy % | **100%** (8/8: 4 flaky-tonapi reads recovered by retry, 1 tonapi-down clean error, 2 ambiguous-state outcomes, 1 no-auto-retry hold) |

**Memory stability:** RSS baseline 28,352 KB → peak 30,372 KB → after recovery
30,068 KB. Total growth across the whole suite ≈ +2.0 MB, retained after the
flood (≈ +1.7 MB vs baseline — consistent with Python allocator arena
retention, not a per-request leak: ~2,800 requests and 9 restarts produced no
continuing growth).

## Gate verdicts

### Reliability — **FAIL**
| Item | Verdict | Evidence |
|---|---|---|
| Purchase isolation | ✅ PASS | 48/48 purchase cycles succeeded during the search flood; 3/3 while the READ breaker was open; purchase pool is never consumed by read traffic (split pools) |
| Queue recovery | ⚠️ PASS with defect | 6th job → clean 429 `QUEUE_FULL`; all 5 jobs drained to `completed` (52.8s); on restart, a live job was swept to `failed`/`QUEUE_INTERRUPTED`. **Defect:** 5/100 items failed with `CONCURRENCY_LIMIT` — see §5.2 |
| Crash recovery | ❌ FAIL | CP1 ✅, CP2 ✅, CP3 ❌, CP4 ❌, CP5 NOT TESTED — detailed in §4 |

### Security — **PASS**
| Item | Verdict | Evidence |
|---|---|---|
| Flood guard (per-IP) | ✅ PASS | 1,000 × 200, first 429 `RATE_LIMIT_EXCEEDED` at request **#1001** exactly |
| Flood guard (per-customer) | ✅ PASS | 999 × 200 + session creation = 1,000 hits, then 429s; rotating source IPs did not help the flooder; 20 follow-ups all rejected |
| Customer isolation | ✅ PASS | Per-cookie failure cohorts: the failing customer's breaker opened while a healthy customer's purchases kept succeeding on the same instance (P3/P5); per-customer lanes and rate counters |
| Abuse protection | ✅ PASS | Excess demand is rejected with clean, bounded codes (`RATE_LIMIT_EXCEEDED`, `CONCURRENCY_LIMIT`, `QUEUE_FULL`, `FRAGMENT_UNAVAILABLE`) — no unbounded queueing or memory growth (RSS +2 MB over the entire suite) |

### Performance — **PASS**
| Item | Verdict | Evidence |
|---|---|---|
| Latency | ✅ PASS | Purchase P50 unchanged under flood (0.504s vs 0.509s baseline); upstream calls abort at the 20s cap (measured 20.1s against a 25s-hanging stub) |
| CPU / RAM | ✅ PASS | Peak RSS 29.7 MB; CPU 3.5% sampled (latency-bound workload) |
| Queue throughput | ✅ PASS | 5 jobs × 20 items prepared in 52.8s at 400 ms upstream latency (≈1.9 items/s, 5-way prep parallelism over the 4-slot purchase lane) — bounded and predictable; item defect cross-ref §5.2 |
| Fairness | ✅ PASS | One unthrottled flooder vs 3 polite customers: polite search **17/17 (100%)**, polite purchases **5/5** |

### Financial Integrity — **PASS** (one sub-item NOT TESTED)
| Item | Verdict | Evidence |
|---|---|---|
| No duplicate purchase | ✅ PASS | Idempotency key replay returned the same order with **zero** new upstream prepare calls; ambiguous orders were never auto-retried (upstream init/broadcast counters unchanged over 8s and 15s observation windows; manual re-submit → `ORDER_NOT_PAYABLE`) |
| No duplicate fee | ✅ PASS | Final ledger audit over all 197 orders: **74 success orders × exactly 1 fee row each; 0 fee rows on every non-success order**; `audit_log` populated (643 rows). Holds across 9 process restarts |
| Correct TON reconciliation | ✅ PASS | With tonapi failing the first 2 attempts per path, wallet reads succeeded 4/4 during a flood (attempts and backoff visible: read latencies 1.55s / 3.06s); tonapi fully down → clean 502 `WALLET_LOOKUP_FAILED` while purchases kept working |
| Crash after fee booked (CP5) | NOT TESTED | The commit→response window could not be provably hit in 2 shotgun rounds (20 concurrent submits + kill-on-commit); the no-duplicate-fee invariant itself is proven by the audit above |

## §4 Crash recovery — the five points

| # | Crash point | Expected | Observed | Verdict |
|---|---|---|---|---|
| CP1 | During prepare (before prepare completes) | Safe retry, no corruption | 1 inert order in `created`, 0 fee rows, 0 broadcasts; fresh purchase after restart succeeded. Nuance: retrying with the *same* idempotency key returns the inert `created` order with `payment=null` — a fresh key is needed to proceed | ✅ PASS |
| CP2 | After prepare, before broadcast | Order recoverable | Order still `prepared` after restart; submitted → `success` (payment TTL 600s leaves ample room) | ✅ PASS |
| CP3 | After broadcast, before confirm | Order lands in `ambiguous`; never auto-retried | Order stranded in **`processing` forever** (unchanged after restart + 15s; upstream counters prove no auto-retry — that half holds). It can never be re-submitted (submit requires `prepared`) and never reaches a terminal state | ❌ **FAIL** |
| CP4 | After confirm, before ledger write | Reconciliation restores the truth | Proven hit (stub counters: confirmReq +1, state-poll +1 — Fragment confirmed) yet after restart + 15s the order is still `processing` with 0 fee rows. Nothing restores it automatically; only manual operator inspection (order id + on-chain history) can | ❌ **FAIL** |
| CP5 | After fee booked, before response sent | No duplicate fee on retry/re-check | Window not provably hit (see Financial Integrity) | NOT TESTED |

Across all crash phases, **9 orders were stranded** (`processing` ×7,
`submitted` ×2) — every mid-submit kill strands its order the same way. No
stranded order had a fee row; none was double-charged; none was auto-retried.

## §5 Root causes & fix sketches (NOT implemented — owner's decision)

### 5.1 CP3/CP4 — no recovery for stale in-flight orders (CRITICAL)
**Mechanism:** `submit_boc` moves an order to `ambiguous` only when it catches
an in-process exception (broadcast/confirm failure). A process kill bypasses
all exception handling. The startup sweep (`recover_queue_jobs`) covers queue
jobs only — there is no sweep or reconciler for orders in `processing` /
`submitted`, so they are stranded permanently.
**Fix sketch:** at startup, sweep orders in `processing`/`submitted` older
than a small threshold to `ambiguous` (never auto-retry — matches the existing
money-safety rule), optionally with a tonapi on-chain check by order id before
sweeping. Then re-run CP3/CP4 + regressions as a separate step.

### 5.2 Queue items dropped under latency (MODERATE, preparation-only)
**Mechanism:** queue preparation runs `QUEUE_PREP_CONCURRENCY = 5` threads
against a per-customer purchase lane of 4 slots with a 5s wait. When a prepare
chain (5 upstream calls) stretches past ~5s under load (400 ms/call +
contention), the waiting item exhausts the wait and fails `CONCURRENCY_LIMIT`
— exactly 1 item per job in this run (95/100 prepared). No money moves in
preparation; the customer must re-queue the failed item.
**Fix sketch:** cap prep concurrency at the lane size (4), or retry
`BusyError` with backoff inside queue preparation.

## §6 Full check list (main run, 32 checks)

P0 baseline ✅ · P1 purchase isolation ✅ · P1 saturation attempt 1 —
inconclusive (see §7A note) · P1 search cache ✅ (30 repeats → 1 upstream call)
· P1b fairness ✅ · P2 `QUEUE_FULL` ✅ · P2 drain ❌ (95/100 items, §5.2) ·
P3 breaker opens + fail-fast ✅ (0 upstream calls while open) · P3 purchase
isolation ✅ · P3 recovery ✅ · P4 Retry-After honoured ✅ · P5 purchase
breaker opens, no order row created while open ✅ · P5 reads unaffected ✅ ·
P5 recovery ✅ · P6 broadcast-fail → ambiguous ✅ · P6 never auto-retried ✅ ·
P6 confirm-fail → ambiguous ✅ · P6 idempotency ✅ · P7 reconciliation retries
✅ · P7 tonapi-down clean error ✅ · P8 20s timeout cap ✅ · P9 per-IP guard ✅
· P9 per-customer guard ✅ · P10 recovery time ✅ · P10 memory stability ✅ ·
CP1 ✅ · CP2 ✅ · CP3 ❌ · CP3 queue-sweep contrast ✅ · CP4 ❌ · CP5 NOT
TESTED · P12 ledger audit ✅ · P12 post-restart health ✅

## §7A What this test PROVES
Our protection layer, running the real production code, behaves as specified:
split-pool purchase isolation under flood; per-pool circuit breakers that open
at 5 consecutive failures, fail fast (zero upstream calls while open), honour
`Retry-After` over the base cooldown, and recover via a single half-open probe;
search/price caching absorbing repeat load; flood guards tripping at exactly
1,000/hr per IP and per customer (IP rotation does not evade the customer
guard); bounded queue with clean rejections and a working restart sweep for
jobs; in-process ambiguous semantics (broadcast/confirm uncertainty →
`ambiguous`, never auto-retried, never re-payable); idempotency; fee booked
exactly once across ~2,800 requests and 9 restarts; TON read reconciliation
with retry/backoff during a flood; the 20s upstream timeout cap; bounded
memory. **Saturation note:** the main run's first saturation attempt (40
threads, 1.5s upstream) was inconclusive — thread-start stagger on this VM
smoothed the burst so no request waited >5s and all 40 succeeded; a disclosed
supplementary run (80 pre-warmed connections, barrier release, 3s upstream)
produced textbook behaviour: waves of 8 succeeding at 3.3/6.4/9.5/12.6s and
**47 × 429 `CONCURRENCY_LIMIT` at ≈5.1s** (the bounded wait expiring), lane
healthy immediately after.

## §7B What this test does NOT prove
- **Fragment's real behaviour:** the stub is our model of Fragment. Real 429
  cadence and thresholds, hash-TTL quirks, anti-bot responses, and real
  confirm-poll timing are untested — that needs the (owner-gated) live test.
- **Real VPS production capacity:** the test ran on this agent VM (1.5 shared
  CPUs); absolute RPS/latency numbers are rig-bound (peak 25 rps reflects the
  latency-bound stub workload and the driver, not a server ceiling). The
  isolated instance's 29.7 MB peak RSS suggests headroom against the VPS's
  ~430 MB, but the VPS is shared with other live services and this was **not**
  a load test of it.
- **Production breaker recovery time:** measured at a 6s test cooldown;
  production cooldown is 60s (expect ~60–66s, and `Retry-After` can extend it).
- **CP5's exact crash window** (fee committed, response unsent) — NOT TESTED;
  only its invariant (no duplicate fee) is proven.
- **Real tonapi behaviour** (rate limits, eventual consistency of the events
  feed) — stubbed here.

## Recommendation
Do not open Public Launch until §5.1 is fixed and CP3/CP4 are re-run green
(separate commit, then failed tests + regressions, per the owner's process).
§5.2 can ship in the same fix batch. Everything else in the acceptance spec
passed with measured evidence.
