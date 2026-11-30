-- Applied to club-chatbot (tumiezjcwnhimwzrpvbu) as migration 20261130002429.
-- Homework 5 Stage 2 requires receipt dates and quantities per SKU for the
-- 366-day stockout projection. Stage 1's read_purchase_orders RPC returns only
-- order headers, so this adds one narrowly scoped read-only RPC.
--
-- Depends on the applied Stage 1 orders migration. No tables, data, RLS
-- policies, or existing functions are changed. This is an internal service
-- RPC, not an additional Python StructuredTool.
--
-- The SQL statements below were submitted through Supabase apply_migration.

begin;

create or replace function inventory_api.read_scheduled_receipts(p_sku text)
returns table (
    due_on date,
    quantity_units integer
)
language sql
stable
security invoker
set search_path = pg_catalog
as $function$
    select o.due_on, l.quantity_units
    from inventory.purchase_orders as o
    join inventory.po_lines as l on l.order_id = o.order_id
    where o.run_id = (
        select d.run_id
        from inventory.demo_state as d
        where d.singleton
    )
      and o.status = 'sent'
      and o.received_on is null
      and l.sku = p_sku
    order by o.due_on, o.order_id
$function$;

-- Remove PostgreSQL's default PUBLIC execute grant, explicitly deny the two
-- client roles, and allow the trusted service-role RPC client only.
revoke all on function inventory_api.read_scheduled_receipts(text)
    from public, anon, authenticated;
grant execute on function inventory_api.read_scheduled_receipts(text)
    to service_role;

commit;
