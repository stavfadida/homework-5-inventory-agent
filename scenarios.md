# Assignment 6 — Combined Task 2, 3, and 5 run

## Run status

**Not run yet.** No execution results have been recorded. Complete this section only after an actual Colab run against the approved project. Record failures as well as successes; do not infer a pass from the expected behavior below.

## Planned reproducible scenario (not an observed result)

The Task 3 seed in `README_STAGE4.md` and migration `20261204100000_task3_random_supplier_messages.sql` deterministically selects a West Supply Co. / PAPER-A4 delay notice on simulated date **2026-03-13**, reporting lead time from 3 to 10 days. This date is a seed-derived test target, not a live observation. Verify the actual message and order data during the run before recording it as observed.

1. Reset the disruption demo using the user-only reset control.
2. Advance the simulated clock using the user-only control to 2026-03-12. This exercises Task 2 sales and generates the deterministic Task 3 notices through that date.
3. Ask the agent to replenish PAPER-A4 and explicitly authorize a simulated order. Record the returned order ID, supplier, status, and due date. The expected target is a West order, but record the actual result.
4. Advance the clock using the user-only control to 2026-03-13. Confirm the new random message's ID, supplier, SKU, received date, and delay text, and confirm the matching order is still sent and not yet due.
5. Ask the agent to assess the delay without requesting cancellation. Record the agent's report and verify that it does not call `cancel_purchase_order` and that the order remains sent.
6. In a separate user message, explicitly request cancellation of the affected order. Record the exact tool request/result and verify the affected order's status is cancelled.

## Observed run record

| Item | Actual observation |
|---|---|
| Run date / Colab notebook revision | Pending run |
| Simulated date before clock advance | Pending run |
| Clock advance result and Task 2 sales evidence | Pending run |
| Random supplier message ID, supplier, SKU, date, and text | Pending run |
| Matching sent order ID, supplier, status, and due date | Pending run |
| Agent response before explicit cancellation request | Pending run |
| Was `cancel_purchase_order` called before user approval? | Pending run |
| Explicit cancellation request | Pending run |
| Exact cancellation tool result and final order status | Pending run |
| Failures, deviations, or limitations | Pending run |
