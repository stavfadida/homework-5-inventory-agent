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

## Local PostgreSQL preflight (2026-12-03)

- Checked for `psql`, `pg_isready`, `postgres`, `initdb`, `pg_ctl`, Docker, and Podman; none are available on PATH. No PostgreSQL Windows service was found, and `TEST_DATABASE_URL` is unset.
- Therefore no isolated local PostgreSQL database is available to this session. The project database `club-chatbot` was not used for integration tests, no software or infrastructure was installed or created, and no database was changed.
- The earlier test result remains **58 passed, 7 skipped**; all seven PostgreSQL integration tests were skipped because `TEST_DATABASE_URL` is unset. Migration execution and the database-backed Task 2 success criteria remain unverified locally.
- The preflight prompt was saved as `prompts/22.md`.

## Supabase migration application and postflight (2026-12-03)

- Before applying, confirmed the target migration was absent from the existing `club-chatbot` history, the four prior migrations were present, `sales_history` still had its original four columns and `(sku, sales_date)` primary key, and simulation state remained March 1, 2026 / March 15, 2026 / USD 20,000.
- Applied only `20261203203611_task2_sales_continue_over_time.sql` through the Supabase migration operation. The operation returned success. Supabase recorded the migration as `task2_sales_continue_over_time` with remote history version `20261203211506`.
- Version note: the remote history version (`20261203211506`) differs from the timestamp in the committed local filename (`20261203203611`). The SQL applied was read from that exact local file. This naming/history discrepancy is recorded for follow-up; no migration file or code was changed after application.
- Postflight found the three new columns `simulated_units_sold`, `units_unmet`, and `is_simulated`; the `sales_history` primary key remains `(sku, sales_date)`. Function-definition hashes changed for `read_sales_history`, `advance_demo_clock`, and `reset_demo`; `receive_due_orders` remained unchanged, as expected.
- All 2,160 sales rows remain. The preflight and postflight MD5 over ordered `(sku, sales_date, units_sold, annotation)` values matched: `13f0345c75536cd5a5c5ce86c5a552e6`. The original date range, 12 March 1 rows, and absence of post-seed rows also remained unchanged.
- Checkpoint preservation was verified using row counts and aggregate content hashes for each checkpoint table; no checkpoint payloads were returned to the client. `inventory_checkpoints` remained at 321 checkpoints, 321 blobs, and 560 writes; legacy `public` checkpoint tables remained at 75 checkpoints, 75 blobs, and 100 writes. Hashes matched preflight exactly, and no checkpoint rows were changed.
- Simulation state remained March 1, 2026, deadline March 15, 2026, USD, and 20,000. No reset or simulation action was run.
- No integration suite was run, as explicitly instructed. Sales-generation behavior has not been live-tested in Supabase; only migration registration, schema/functions, and data preservation were verified.
- The application prompt was saved as `prompts/23.md`.

## Read-only simulation check, March 15–17 (2026-12-04)

- Queried the 12 active products against `sales_history` for March 15, 16, and 17. All 36 product/date combinations have a row and are marked `is_simulated=true`.
- PAPER-A4 has demand 20 on each day under the retained seed pattern. Actual sales were 0 and unmet demand was 20 on each of March 15, 16, and 17.
- The other 11 products also have simulated rows on all three days, but their actual sales are 0; unmet demand is recorded (7 on March 15, 21 on March 16, 20 on March 17 under the existing seed formula).
- Current on-hand stock is 0 for all 12 products, so no other product with available inventory could be used to verify positive post-deadline sales. The rows show the demand pattern continues after March 15, but positive actual sales after that date were not demonstrated because inventory was exhausted.
- The simulated date is March 18, 2026. No data was changed, the clock was not advanced, and the simulation was not reset.
- The prompt was saved as `prompts/25.md`.

## Focused estimate-demand regression test (2026-12-04)

- Added one opt-in integration regression in `tests/test_postgres_integration.py`, using the existing `stage1_test_db` fixture. A small test-only adapter routes the real `InventoryService.estimate_demand` calls to the actual `read_demo_state` and `read_sales_history` PostgreSQL functions.
- The test resets and advances only the isolated fixture database to March 10 inside one transaction, then verifies the 90-row window from December 10 through March 9, exclusion of March 10, inclusion of the eight new March 2–9 sales rows, and the March 9 actual/unmet split (0 sold, 20 unmet). It checks that increasing a simulated actual sale by 90 changes the service estimate by one daily unit, while changing only `units_unmet` leaves the estimate unchanged. All test mutations are rolled back.
- No business logic or migration was changed, and the active `club-chatbot` project was not accessed for this test.
- Final `python -m pytest -q`: **58 passed, 8 skipped**. The new regression and the other PostgreSQL integration tests were skipped because `TEST_DATABASE_URL` is unset; the regression has not been executed against PostgreSQL.
- Regenerated the Colab notebook with the existing builder (54 cells; outputs cleared). Notebook structure/consistency tests passed in the final suite.
- The prompt was saved as `prompts/26.md`.
