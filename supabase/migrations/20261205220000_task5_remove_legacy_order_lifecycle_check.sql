-- Task 5 follow-up: remove the original Stage 1 lifecycle check.
-- Task 5 adds the cancelled lifecycle through purchase_orders_delivery_dates_ck,
-- but the original unnamed Stage 1 check also remains and rejects that state.
begin;

alter table inventory.purchase_orders
    drop constraint if exists purchase_orders_check1;

commit;
