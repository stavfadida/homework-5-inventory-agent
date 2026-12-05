# Assignment 6 — Task 5 Run Log

## Follow-up migration deployment (2026-12-05)

- Saved the deployment request verbatim in `prompts/39.md`.
- Preflight confirmed the target was Supabase project `club-chatbot` (`tumiezjcwnhimwzrpvbu`). The authenticated Supabase CLI was version 3.5.0. `supabase migration list --remote` showed prior local and remote versions matching and only `20261205220000_task5_remove_legacy_order_lifecycle_check.sql` pending.
- Reviewed the migration: its only schema operation is `ALTER TABLE inventory.purchase_orders DROP CONSTRAINT IF EXISTS purchase_orders_check1`. It does not update, delete, insert, or reset data.
- The CLI dry run listed exactly that one migration. Applied it with `supabase db push --remote --skip-vault --yes`; the CLI reported successful application. No vault, seed, or role changes were included.
- Postflight `supabase migration list --remote` showed local and remote version `20261205220000` matching; all migrations in the list matched.
- The obsolete `purchase_orders_check1` constraint is absent. The retained `purchase_orders_status_check` explicitly allows `draft`, `sent`, `received`, and `cancelled`. The retained `purchase_orders_delivery_dates_ck` enforces the required date/null shape for each of those four statuses. Other purchase-order checks remain present.
- The simulation date remained `2026-03-13` (deadline `2026-03-15`). The existing order remained `sent`; the order counts remained one sent order and zero cancelled orders. No order was cancelled and the simulation was not reset or advanced.
- Before/after row counts and content digests matched for `demo_state` (1 row), `purchase_orders` (1), `po_lines` (1), `stock` (12), `sales_history` (2,292), and `supplier_messages` (18). This confirms those rows were unchanged by deployment.
- No application code, order, or simulation data was changed. The migration affects only the obsolete constraint; it was applied to the existing project after explicit user approval.
