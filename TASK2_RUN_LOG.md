# Assignment 6 Task 2 Run Log

## Scope and implementation

- Added `supabase/migrations/20261203203611_task2_sales_continue_over_time.sql`. It extends the existing `inventory.sales_history` table with simulated-sale, unmet-demand, and simulated-row fields; updates the existing clock, reset, and read-history functions; and allows the simulated clock to pass the planning deadline. The seeded history and prior migrations remain unchanged. No migration was applied to Supabase.
- `advance_demo_clock` now processes each elapsed date from the previous simulated date through the day before the target. It receives deliveries before each day's sales, records actual sales up to available stock, records unmet demand, and receives any deliveries due on the target date before returning. The target date's sales happen only when a later clock advance passes that date.
- The existing March 1 row is retained. Its seeded `units_sold` value is not overwritten; the simulation overlay records the actual sale and unmet amount on that row. Later dates use rows in the same table. Reset removes only generated rows and clears the March 1 overlay.
- `read_sales_history` now returns the 90 completed days before the simulated date, excluding the simulated current date. `InventoryService` uses the prior completed date as the average-demand window end.
- The Gradio interface and model tool list were not changed. The notebook's operator receipt note and `README_STAGE4.md` now describe that clock advancement itself receives due orders.

## Seed-pattern clarification

The existing seed defines PAPER-A4 demand Monday through Sunday as `20, 20, 22, 20, 20, 18, 20`. March 1, 2026 is Sunday, so the March 1–7 sequence is `20, 20, 20, 22, 20, 20, 18`, totaling 140. The instructor's example sequence is `20, 22, 20, 20, 22, 24, 12`, also totaling 140, but differs on individual days. Per the approved implementation direction, the seed was not changed. The exact instructor daily sequence is therefore **not met and is not reported as verified**. Under the retained seed, March 8 demand is 20 and March 9 demand is 20; after the first week leaves 20 units, March 8 sells those 20 and March 9 has 20 units unmet.

## Tests and demonstrations changed

- Updated the existing send/receipt integration test to assert a due order is received by clock advancement on its due date, and that the operator receipt function then reports no additional receipt. This reflects the new clock behavior.
- Updated the service test history fixture to end on February 28 when the simulated date is March 1, matching the completed-day convention.
- Updated the notebook's due-receipt operator instructions and the Stage 4 README explanation. No scenario demonstration was removed.

## New tests

- Added an estimate-demand unit test verifying the March 10 estimate window is December 10 through March 9, exactly 90 completed days.
- Added opt-in PostgreSQL integration tests for seven-day sales and inventory, the preserved March 1 seed row, stockout/unmet demand without negative stock, same-day delivery availability, continuing past March 15, and the 90-day history RPC window.

## Verification results

- `python -m pytest -q`: **58 passed, 7 skipped**. The skipped tests are PostgreSQL integration tests because `TEST_DATABASE_URL` is unset. Their SQL and behavior have not been executed against PostgreSQL in this environment.
- Regenerated `notebooks/stage3_inventory_agent.ipynb` with `scripts/build_stage3_notebook.py` (54 cells; outputs cleared). The notebook consistency/structure tests passed in the final test run.
- Notebook and SQL migration were not run in Colab or against Supabase. A local disposable PostgreSQL/Supabase test database is still required to validate the migration and execute the integration tests.
