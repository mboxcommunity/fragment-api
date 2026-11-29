# Phase 5 Acceptance Test — Protection Layer (owner-specified 2026-11-29)

Public Launch gate: BOTH a failure-injection test and a real load test must pass.
Code review alone is not sufficient.

## Stress Test Scenario — Failure Simulation

1. Flood the Search API.
2. Fill the Search Queue to capacity.
3. Simulate Fragment returning `429 Too Many Requests`.
4. Verify the Circuit Breaker opens (and probes/recovers correctly).
5. At the same time, exercise Purchase Prepare / Confirm / Status.
6. Verify TON Reconciliation keeps working throughout.

## Pass Criteria

- The Search flood cannot consume the Purchase Pool.
- Purchases do not fail because of the Search flood.
- An ambiguous order is NEVER automatically re-purchased.
- TON Reconciliation continues to work during the flood and the breaker-open state.
- VPS CPU/RAM do not spike excessively.
- After the test, Queue and Circuit Breaker return to normal operation.

## Design principles under test

- **Isolation** — one customer's abuse must not affect all customers.
- **Resilience** — when Fragment is unavailable, other functions keep working.
- **Recovery** — uncertain money/transaction states are reconciled, never blindly retried.

## Notes

- The 1,000/hr IP and per-customer guards are flood protection only, NOT capacity guarantees.
- Real capacity numbers come from this load test, not from the guard values.

## Owner additions (2026-11-29 14:11)

Extra checks:
- **Memory Stability** — RAM must come back down after the flood (report before / peak / after).
- **Recovery Time** — seconds from breaker-open / flood-stop until normal operation resumes.
- **Request Fairness** — one flooding customer must not starve other customers.
- **Crash Recovery** — an order stranded in `processing` by a mid-submit crash must be recoverable/reconcilable. (Known Phase 4 gap: the startup sweep covers queue jobs, not in-flight orders — test current behavior honestly.)

Report metrics table (measured values required):
Total Requests · Peak Requests/sec · Purchase Success Rate % · Purchase Latency P50/P95/P99 · Search Rejection Rate % · Queue Maximum Depth · Peak RAM MB · Peak CPU % · Breaker Recovery (s) · Reconciliation Accuracy %

The report must SEPARATE: (A) what the stub-upstream test proves — our protection layer works; (B) what it does NOT prove — Fragment's real rate limits and real production capacity.

Final gate categories (all required): **Reliability** (purchase isolation, queue recovery, crash recovery) · **Security** (flood protection, customer isolation, abuse prevention) · **Performance** (latency, CPU/RAM, queue throughput) · **Financial Integrity** (no duplicate purchase, no duplicate fee, correct TON reconciliation).

A FAIL's root cause matters more than the PASS count.

## Owner acceptance review rules (2026-11-29 14:12)

Crash Recovery is tested at FIVE crash points:
| Crash point | Expected state |
|---|---|
| Before prepare | Safe retry |
| After prepare, before broadcast | Recoverable |
| After broadcast, before confirm | `ambiguous` — never auto-retried |
| After confirm, before ledger write | Reconciliation restores truth |
| After fee booked, before response | No duplicate fee |

Report rules:
- PASS requires test evidence. FAIL requires a root cause. Untestable = NOT TESTED.
- Stub-test results and production capacity stay separate.
- Any critical failure ⇒ overall Launch Gate = FAIL.
- NO silent fixes: an original FAIL stays in the record; a fix is a separate commit, followed by a re-run of the failed test plus regression tests.
- The owner gives no Public Launch approval until the Phase 5 results are in and reviewed (verdict per item, failure consequences, financial risk, fix priority).

## Owner review structure (2026-11-29 14:13)

Every result is reviewed in this order:
1. **Test Result** — PASS / FAIL / NOT TESTED
2. **Root Cause** — why it happened
3. **Impact** — on users, the system, and money
4. **Severity** — Critical / High / Medium / Low
5. **Recommended Fix** — how it should be fixed
6. **Retest & Regression** — what must be re-checked after a fix
7. **Launch Gate** — final state of the 4 gates

The original FAIL record is never rewritten: a successful fix does not retroactively turn the original test into a pass. No Public Launch PASS until the Phase 5 results are reviewed.
