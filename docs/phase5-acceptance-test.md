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
