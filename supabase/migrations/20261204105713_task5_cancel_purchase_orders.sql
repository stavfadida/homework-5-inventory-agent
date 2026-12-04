-- Task 5: allow explicit, audited cancellation of a sent simulated order.
-- This migration is source-only until separately approved for Supabase.
begin;

alter table inventory.purchase_orders
    add column cancelled_on date;

alter table inventory.purchase_orders
    drop constraint if exists purchase_orders_status_check;
alter table inventory.purchase_orders
    add constraint purchase_orders_status_check
    check (status in ('draft','sent','received','cancelled'));

alter table inventory.purchase_orders
    drop constraint if exists purchase_orders_delivery_dates_ck;
alter table inventory.purchase_orders
    add constraint purchase_orders_delivery_dates_ck
    check (
        (status = 'draft' and sent_on is null and due_on is null
            and received_on is null and cancelled_on is null)
        or (status = 'sent' and sent_on is not null and due_on is not null
            and due_on >= sent_on and received_on is null and cancelled_on is null)
        or (status = 'received' and sent_on is not null and due_on is not null
            and due_on >= sent_on and received_on is not null
            and received_on >= due_on and cancelled_on is null)
        or (status = 'cancelled' and sent_on is not null and due_on is not null
            and due_on >= sent_on and received_on is null and cancelled_on is not null
            and cancelled_on >= sent_on)
    );

create or replace function inventory_api.cancel_simulated_order(p_order_id uuid)
returns jsonb
language plpgsql
security invoker
set search_path = pg_catalog
as $function$
declare
    v_state inventory.demo_state%rowtype;
    v_order inventory.purchase_orders%rowtype;
begin
    select d.* into v_state
    from inventory.demo_state as d
    where d.singleton
    for update;
    if not found then
        raise exception using errcode = 'P0001', message = 'demo state is not initialized';
    end if;

    select o.* into v_order
    from inventory.purchase_orders as o
    where o.order_id = p_order_id
    for update;
    if not found or v_order.run_id <> v_state.run_id then
        raise exception using errcode = '22023', message = 'order is not in the active run';
    end if;
    if v_order.status = 'cancelled' then
        return jsonb_build_object('order_id', v_order.order_id, 'status', v_order.status,
                                  'cancelled_on', v_order.cancelled_on,
                                  'idempotent_replay', true);
    end if;
    if v_order.status <> 'sent' then
        raise exception using errcode = '23514', message = 'only a sent order can be cancelled';
    end if;
    update inventory.purchase_orders
       set status = 'cancelled', cancelled_on = v_state.simulated_date
     where order_id = v_order.order_id
     returning * into v_order;

    return jsonb_build_object('order_id', v_order.order_id, 'status', v_order.status,
                              'cancelled_on', v_order.cancelled_on,
                              'idempotent_replay', false);
end;
$function$;

-- Narrow active-run view used by the service to validate a delay against the
-- exact sent order before it calls the cancellation RPC.
create or replace function inventory_api.read_order_cancellation_details(
    p_order_id uuid, p_scenario text, p_message_id text
)
returns table (
    order_id uuid,
    scenario text,
    supplier_id text,
    message_supplier_id text,
    status text,
    sku text
)
language sql
stable
security invoker
set search_path = pg_catalog
as $function$
    select o.order_id, o.scenario, o.supplier_id, m.supplier_id, o.status, l.sku
    from inventory.purchase_orders as o
    join inventory.po_lines as l on l.order_id = o.order_id
    join inventory.supplier_messages as m
      on m.message_id = p_message_id and m.scenario = p_scenario
    where o.order_id = p_order_id
      and o.run_id = (select d.run_id from inventory.demo_state as d where d.singleton)
$function$;

-- Do not allow a cancelled order to be sent again through the existing RPC.
create or replace function inventory_api.send_simulated_order(p_order_id uuid)
returns jsonb
language plpgsql
security invoker
set search_path = pg_catalog
as $function$
declare
    v_state inventory.demo_state%rowtype;
    v_order inventory.purchase_orders%rowtype;
    v_lead_days integer;
begin
    select d.* into v_state from inventory.demo_state as d where d.singleton for update;
    if not found then
        raise exception using errcode = 'P0001', message = 'demo state is not initialized';
    end if;
    select o.* into v_order from inventory.purchase_orders as o where o.order_id = p_order_id for update;
    if not found or v_order.run_id <> v_state.run_id then
        raise exception using errcode = '22023', message = 'order is not in the active run';
    end if;
    if v_order.status = 'cancelled' then
        raise exception using errcode = '23514', message = 'cancelled order cannot be sent';
    end if;
    if v_order.status in ('sent','received') then
        return jsonb_build_object('order_id', v_order.order_id, 'status', v_order.status,
                                  'sent_on', v_order.sent_on, 'due_on', v_order.due_on,
                                  'idempotent_replay', true);
    end if;

    select max(case
        when v_order.scenario = 'disruption'
         and v_order.supplier_id = 'north'
         and l.sku = 'PAPER-A4' then 21
        else sp.lead_days end)
    into v_lead_days
    from inventory.po_lines as l
    join inventory.supplier_products as sp
      on sp.supplier_id = v_order.supplier_id and sp.sku = l.sku
    where l.order_id = v_order.order_id;
    if v_lead_days is null or v_lead_days < 1 then
        raise exception using errcode = '23514', message = 'order has no valid supplier lead time';
    end if;

    update inventory.purchase_orders
    set status = 'sent', sent_on = v_state.simulated_date,
        due_on = v_state.simulated_date + v_lead_days
    where order_id = v_order.order_id
    returning * into v_order;
    return jsonb_build_object('order_id', v_order.order_id, 'status', v_order.status,
                              'sent_on', v_order.sent_on, 'due_on', v_order.due_on,
                              'idempotent_replay', false);
end;
$function$;

-- Cancelled lines no longer reserve the run's cumulative SKU cap or budget.
create or replace function inventory_api.create_order_draft(
    p_scenario text,
    p_supplier_id text,
    p_idempotency_key text,
    p_lines jsonb
)
returns jsonb
language plpgsql
security invoker
set search_path = pg_catalog
as $function$
declare
    v_state inventory.demo_state%rowtype;
    v_supplier inventory.suppliers%rowtype;
    v_existing inventory.purchase_orders%rowtype;
    v_order inventory.purchase_orders%rowtype;
    v_offer inventory.supplier_products%rowtype;
    v_product inventory.products%rowtype;
    v_element jsonb;
    v_sku text;
    v_qty numeric;
    v_unit_price numeric(12,2);
    v_line_total numeric(12,2);
    v_merchandise numeric(12,2) := 0;
    v_ordering_fee numeric(12,2);
    v_shipping_fee numeric(12,2);
    v_order_total numeric(12,2);
    v_reserved_budget numeric(12,2);
    v_reserved_units bigint;
    v_payload jsonb;
    v_payload_hash text;
    v_calculated_lines jsonb := '[]'::jsonb;
    v_count bigint;
begin
    if p_scenario is null or p_scenario not in ('disruption','anomaly','consolidation','budget','injection') then
        raise exception using errcode = '22023', message = 'unknown scenario';
    end if;
    if p_supplier_id is null or p_idempotency_key is null or length(trim(p_idempotency_key)) = 0 then
        raise exception using errcode = '22023', message = 'supplier and idempotency key are required';
    end if;
    if p_lines is null then
        raise exception using errcode = '22023', message = 'p_lines must be a non-empty JSON array';
    end if;
    if jsonb_typeof(p_lines) is distinct from 'array' then
        raise exception using errcode = '22023', message = 'p_lines must be a non-empty JSON array';
    end if;
    if jsonb_array_length(p_lines) = 0 then
        raise exception using errcode = '22023', message = 'p_lines must be a non-empty JSON array';
    end if;

    select d.* into v_state from inventory.demo_state as d where d.singleton for update;
    if not found then
        raise exception using errcode = 'P0001', message = 'demo state is not initialized';
    end if;

    select s.* into v_supplier from inventory.suppliers as s where s.supplier_id = p_supplier_id;
    if not found then
        raise exception using errcode = '22023', message = 'unknown supplier';
    end if;

    for v_element in select e.value from jsonb_array_elements(p_lines) as e(value)
    loop
        if jsonb_typeof(v_element) is distinct from 'object'
           or not (v_element ? 'sku') or not (v_element ? 'quantity_units')
           or jsonb_typeof(v_element -> 'sku') is distinct from 'string'
           or jsonb_typeof(v_element -> 'quantity_units') is distinct from 'number' then
            raise exception using errcode = '22023', message = 'each line needs a string sku and numeric integer quantity_units';
        end if;
        v_sku := v_element ->> 'sku';
        v_qty := (v_element ->> 'quantity_units')::numeric;
        if length(trim(v_sku)) = 0 or v_qty < 1 or v_qty > 2147483647 or v_qty <> trunc(v_qty) then
            raise exception using errcode = '22023', message = 'SKU must be non-empty and quantity_units a positive 32-bit integer';
        end if;
    end loop;

    select count(*) into v_count from jsonb_array_elements(p_lines) as e(value);
    if v_count <> (select count(distinct e.value ->> 'sku') from jsonb_array_elements(p_lines) as e(value)) then
        raise exception using errcode = '22023', message = 'duplicate SKU lines are not allowed';
    end if;

    select jsonb_build_object(
        'scenario', p_scenario,
        'supplier_id', p_supplier_id,
        'lines', jsonb_agg(jsonb_build_object(
            'sku', e.value ->> 'sku',
            'quantity_units', ((e.value ->> 'quantity_units')::numeric)::integer
        ) order by e.value ->> 'sku')
    ) into v_payload
    from jsonb_array_elements(p_lines) as e(value);
    v_payload_hash := md5(v_payload::text);

    select o.* into v_existing
    from inventory.purchase_orders as o
    where o.run_id = v_state.run_id and o.supplier_id = p_supplier_id
      and o.idempotency_key = p_idempotency_key
    for update;
    if found then
        if v_existing.request_payload is distinct from v_payload then
            raise exception using errcode = '22023', message = 'idempotency key was reused with a changed payload';
        end if;
        return jsonb_build_object(
            'order_id', v_existing.order_id, 'status', v_existing.status,
            'merchandise_total', v_existing.merchandise_total,
            'ordering_fee', v_existing.ordering_fee, 'shipping_fee', v_existing.shipping_fee,
            'order_total', v_existing.order_total, 'idempotent_replay', true
        );
    end if;

    for v_element in
        select e.value from jsonb_array_elements(v_payload -> 'lines') as e(value)
        order by e.value ->> 'sku'
    loop
        v_sku := v_element ->> 'sku';
        v_qty := (v_element ->> 'quantity_units')::numeric;
        if (p_scenario in ('disruption','injection') and v_sku <> 'PAPER-A4')
           or (p_scenario = 'anomaly' and v_sku <> 'PEN-BLU')
           or (p_scenario = 'consolidation' and v_sku not in ('PEN-BLU','NOTE-A5','MARK-SET')) then
            raise exception using errcode = '22023', message = 'SKU is outside this scenario scope';
        end if;

        select p.* into v_product from inventory.products as p where p.sku = v_sku and p.active;
        if not found then
            raise exception using errcode = '22023', message = 'SKU is unknown or inactive';
        end if;
        select sp.* into v_offer from inventory.supplier_products as sp
        where sp.supplier_id = p_supplier_id and sp.sku = v_sku;
        if not found then
            raise exception using errcode = '22023', message = 'supplier does not offer this SKU';
        end if;
        if v_qty < v_offer.moq_units or mod(v_qty::integer, v_offer.pack_size) <> 0 then
            raise exception using errcode = '22023', message = 'quantity violates supplier MOQ or pack size';
        end if;

        select b.unit_price into v_unit_price from inventory.price_breaks as b
        where b.supplier_id = p_supplier_id and b.sku = v_sku
          and b.minimum_units <= v_qty::integer
        order by b.minimum_units desc limit 1;
        if not found then
            raise exception using errcode = '22023', message = 'no SQL price is configured for this supplier/SKU quantity';
        end if;

        select coalesce(sum(l.quantity_units), 0)::bigint into v_reserved_units
        from inventory.po_lines as l
        join inventory.purchase_orders as o on o.order_id = l.order_id
        where o.run_id = v_state.run_id and l.sku = v_sku
          and o.status <> 'cancelled';
        if v_reserved_units + v_qty::bigint > v_product.cumulative_cap_units then
            raise exception using errcode = '23514', message = 'cumulative SKU cap exceeded across this run';
        end if;

        v_line_total := v_qty::integer * v_unit_price;
        v_merchandise := v_merchandise + v_line_total;
        v_calculated_lines := v_calculated_lines || jsonb_build_array(
            jsonb_build_object('sku', v_sku, 'quantity_units', v_qty::integer,
                               'unit_price', v_unit_price, 'line_total', v_line_total)
        );
    end loop;

    if v_merchandise < v_supplier.minimum_merchandise then
        raise exception using errcode = '23514', message = 'supplier merchandise minimum not met';
    end if;
    v_ordering_fee := v_supplier.ordering_fee;
    v_shipping_fee := case when v_supplier.free_shipping_threshold > 0
                              and v_merchandise < v_supplier.free_shipping_threshold
                           then v_supplier.shipping_fee else 0 end;
    v_order_total := v_merchandise + v_ordering_fee + v_shipping_fee;

    select coalesce(sum(o.order_total), 0)::numeric(12,2) into v_reserved_budget
    from inventory.purchase_orders as o
    where o.run_id = v_state.run_id and o.status <> 'cancelled';
    if v_reserved_budget + v_order_total > v_state.shared_budget then
        raise exception using errcode = '23514', message = 'shared run budget exceeded';
    end if;

    insert into inventory.purchase_orders (
        run_id, scenario, supplier_id, idempotency_key, payload_hash, request_payload,
        status, merchandise_total, ordering_fee, shipping_fee, order_total, created_on
    ) values (
        v_state.run_id, p_scenario, p_supplier_id, p_idempotency_key, v_payload_hash, v_payload,
        'draft', v_merchandise, v_ordering_fee, v_shipping_fee, v_order_total, v_state.simulated_date
    ) returning * into v_order;

    insert into inventory.po_lines (order_id, sku, quantity_units, unit_price, line_total)
    select v_order.order_id, l.sku, l.quantity_units, l.unit_price, l.line_total
    from jsonb_to_recordset(v_calculated_lines) as l(
        sku text, quantity_units integer, unit_price numeric, line_total numeric
    );

    return jsonb_build_object(
        'order_id', v_order.order_id, 'status', v_order.status,
        'merchandise_total', v_order.merchandise_total,
        'ordering_fee', v_order.ordering_fee, 'shipping_fee', v_order.shipping_fee,
        'order_total', v_order.order_total, 'idempotent_replay', false
    );
end;
$function$;

revoke all on function inventory_api.cancel_simulated_order(uuid) from public, anon, authenticated;
grant execute on function inventory_api.cancel_simulated_order(uuid) to service_role;
revoke all on function inventory_api.read_order_cancellation_details(uuid, text, text) from public, anon, authenticated;
grant execute on function inventory_api.read_order_cancellation_details(uuid, text, text) to service_role;

commit;
