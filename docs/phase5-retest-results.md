# Phase 5 Retest — Crash Recovery Fix (§5.1)

**Date:** 2026-11-29 · **Fix approved by owner:** 2026-11-29 14:38
**Original result:** `docs/phase5-test-results.md` — **LAUNCH GATE: FAIL**
(CP3 + CP4, crash recovery). That record is unchanged and stands: the
original test failed, and this retest does not rewrite it. This file
documents the fix and the re-run of the failed tests plus the full
regression suite, per the owner's process (separate commit → re-run
failed tests → regressions).

**Method:** same rig as Phase 5 — isolated instance of the real
`api/server.py` + `engine/` code on this VM (port 8899, own DBs),
Fragment upstream and tonapi replaced by the same controllable stub,
fake cookies only, production protection constants (breaker cooldown
6s in the rig vs 60s production, as before). The only code difference
from the Phase 5 run is the §5.1 fix below. Production was not touched
by the test; the fix was deployed to production separately (see
Deployment) and verified on the public API domain.

## The fix (§5.1 only — §5.2 untouched, per owner's scope)

**Root cause (from the original results):** `submit_boc` moves an
order to `ambiguous` only when it catches an in-process exception. A
process kill bypasses all exception handling, and the Phase 4 startup
sweep covered queue jobs only — orders in `processing`/`submitted`
were stranded permanently.

**Change (2 files):**

- `engine/orders.py` — new `OrderStore.inflight_orders()`: returns
  orders in the post-broadcast in-flight states `submitted` and
  `processing`, oldest first. (`created`/`prepared` are deliberately
  excluded: no broadcast has been attempted for them, CP1/CP2 proved
  both safely recoverable as-is, and a `prepared` order must remain
  submittable after a restart.)
- `api/server.py` — new `recover_inflight_orders()`, called at
  startup immediately after the existing queue sweep and before the
  server accepts traffic: each in-flight order is transitioned to
  `ambiguous` with error `CRASH_RECOVERED` (audited as
  `order.ambiguous` by the store, like every transition) and its
  signed webhook is fired via the same `_notify` path `submit_boc`
  uses for ambiguous outcomes.

**Why no age threshold:** the sweep runs before this process accepts
any traffic, and `submitted`/`processing` are only ever entered
synchronously inside a submit request — so every row the sweep sees
belongs to a previous, dead process by construction (the deployment
is a single systemd instance on a fixed port; a new instance starts
only after the old one exits). A time-based threshold would leave a
freshly killed order stranded for exactly that window — the CP3/CP4
failure mode — while protecting against a concurrent-writer scenario
this topology cannot produce.

**Invariants preserved:** terminal statuses stay immutable (the
store's guard is untouched); an ambiguous order books **no fee**
(fees book only on the transition into `success` in
`mark_success`); ambiguous orders are **never** auto-retried or
re-paid (re-submit returns `ORDER_NOT_PAYABLE`); reconciliation
remains by order id + on-chain history via the existing inspection
path — the sweep changes no client-visible contract, so the Python
and JS SDKs are unchanged (no version bump, nothing published).

## Retest verdicts — the five crash points

| # | Crash point | Original | Retest | Evidence (retest) |
|---|---|---|---|---|
| CP1 | During prepare | ✅ PASS | ✅ PASS | 1 inert `created` order, 0 fee rows, 0 broadcasts; fresh purchase after restart OK (unchanged behaviour — sweep does not touch `created`) |
| CP2 | After prepare, before broadcast | ✅ PASS | ✅ PASS | Order `prepared` → restart → still `prepared` → submit → `success` (sweep does not touch `prepared`) |
| CP3 | After broadcast, before confirm | ❌ **FAIL** | ✅ **PASS** | Order `ord_6fe36d6f53704f7a83c7` was `processing` at kill; after restart: **`ambiguous`**; still `ambiguous` after +15s; upstream re-prepare attempts delta = **0** (never auto-retried); fee rows = **0**; manual re-submit → `ORDER_NOT_PAYABLE` |
| CP4 | After confirm, before ledger write | ❌ **FAIL** | ✅ **PASS** | Order `ord_cfeea42846234f47963c`: stub counters prove Fragment confirm fully succeeded (confirmReq ok +1, state poll ok +1) but the process died before `mark_success`; after restart + 15s: **`ambiguous` / `CRASH_RECOVERED`**, fee rows = **0** — swept at startup instead of stranded in `processing`. Truth restoration remains the standing operator reconciliation (order id + on-chain history) |
| CP5 | After fee booked, before response | NOT TESTED | NOT TESTED | Window again not provably hit in 2 shotgun rounds (single socket write); not forced. The no-duplicate-fee invariant is proven by the ledger audit below |

Queue contrast check (CP3 phase): queue jobs are still swept to
`failed`/`QUEUE_INTERRUPTED` on restart — ✅ PASS, unchanged.

## Regression — full suite re-run (33 checks, compared to Phase 5)

Every check that passed in the original Phase 5 run passes here. The
only verdict changes are CP3 and CP4 (FAIL → PASS, the fix targets).
Two checks fail **identically to the original run** — pre-existing,
not regressions:

- **Read-lane saturation (rig artifact, same as Phase 5 §7A):** the
  main-run burst was again smoothed by thread-start stagger on this
  VM (40 ok, 0 rejections) — the Phase 5 supplementary run already
  produced the textbook saturation evidence (47 × 429
  `CONCURRENCY_LIMIT`); nothing about the fix touches the read lane.
- **Queue drain 95/100 (the §5.2 defect):** identical numbers to the
  original run (95/100 items prepared, 52.8s drain). §5.2 was
  explicitly out of scope for this fix (separate owner decision).

**Phase 5 essentials, re-measured:**

| Metric | Phase 5 | Retest |
|---|---|---|
| Total requests | 2,799 | 2,806 |
| Purchase success | 100% (70/70) | **100% (71/71)**, incl. 49/49 cycles during the search flood, 0 failures |
| Purchase latency P50/P95/P99 | 0.505/0.636/0.944s | 0.504/0.560/0.743s (flat under flood, as before) |
| Reconciliation accuracy | 100% (8/8) | 100% |
| Peak RAM / CPU | 29.7 MB / 3.5% | 30.4 MB / 3.4% |
| Stranded `processing` orders at audit | **9** | **0** |
| Ledger audit | 74 successes × 1 fee row, 0 elsewhere | **75 successes × exactly 1 fee row; 0 fee rows on every non-success** (198 orders; statuses: success 75, prepared 106, created 6, ambiguous 11); audit_log 658 rows |
| Final health | ✅ | ✅ fresh purchase cycle on the final restarted instance |

## Deployment

The fix was deployed to the production VPS (`fragapi`, systemd,
:8796) after the local retest passed: previous `api/server.py` and
`engine/orders.py` backed up on the VPS (`.bak-20261129`), new files
uploaded (md5-identical to the tested copies), `fragapi` restarted
(`fragtunnel` untouched). Pre-restart, the production orders DB held
9 orders, all `created` (Phase 4 smoke), 0 fee rows, nothing
in-flight — so the production sweep was a no-op on first boot, as
expected pre-launch. Post-deploy verification on the public domain
`fragment-api.mboxcommunity.org`: `/health` 200, keyless session
created (HMAC identity issued), `GET /api/v1/orders` 200,
`/api/v1/commission/rates` 200.

## What this retest does NOT change

- The original Phase 5 **LAUNCH GATE: FAIL** record stands
  (`docs/phase5-test-results.md`, unedited).
- §7B of the original results still applies in full: Fragment's real
  rate limits, real VPS production capacity, production 60s breaker
  timing, and CP5's exact window remain unproven by stub testing.
- §5.2 (queue-prep item drops) remains an open, separate decision.
- Whether the Launch Gate now passes is the **owner's** call on this
  evidence (Reliability's crash-recovery item was the only critical
  failure; it now passes with the queue-recovery §5.2 caveat
  unchanged).
