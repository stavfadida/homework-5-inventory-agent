-- PROPOSAL ONLY - NOT APPLIED
-- Prerequisite: review and apply stage1_inventory_base_proposal.sql first.
-- Adds transactional order controls, narrow RPCs, admin-only reset/clock/receipt
-- operations, least-privilege grants, and indexes for the expected query paths.
-- Data tables remain in the private, unexposed inventory schema. Only the
-- approved model-facing RPCs below live in inventory_api, the sole schema to
-- expose through PostgREST. inventory_admin remains unexposed.
-- service_role has underlying inventory table privileges because these
-- SECURITY INVOKER functions run with caller privileges. Keep its secret in a
-- trusted backend; give the model only an allowlist of inventory_api tools and
-- no SQL/database connection. Do not expose inventory through PostgREST.

begin;

-- Store the normalized caller payload so a reused key can be compared exactly.
alter table inventory.purchase_orders
    add column request_payload jsonb not null default '{}'::jsonb;

alter table inventory.purchase_orders
    add constraint purchase_orders_request_payload_object_ck
    check (jsonb_typeof(request_payload) = 'object');

-- A sent or received order must have a due date. Keep the original status check
-- and strengthen it with this delivery-date invariant.
alter table inventory.purchase_orders
    add constraint purchase_orders_delivery_dates_ck
    check (
        (status = 'draft' and sent_on is null and due_on is null and received_on is null)
        or (status = 'sent' and sent_on is not null and due_on is not null
            and due_on >= sent_on and received_on is null)
        or (status = 'received' and sent_on is not null and due_on is not null
            and due_on >= sent_on and received_on is not null and received_on >= due_on)
    );

-- FK and workload indexes not already supplied by primary/unique constraints.
create index supplier_products_sku_idx on inventory.supplier_products (sku);
create index supplier_messages_supplier_idx on inventory.supplier_messages (supplier_id);
create index purchase_orders_supplier_idx on inventory.purchase_orders (supplier_id);
create index purchase_orders_run_status_idx on inventory.purchase_orders (run_id, status);
create index purchase_orders_due_sent_idx on inventory.purchase_orders (due_on, order_id)
    where status = 'sent';
create index po_lines_sku_idx on inventory.po_lines (sku);

create schema if not exists inventory_admin;
revoke all on schema inventory_admin from public, anon, authenticated;
grant usage on schema inventory_admin to service_role;

create schema if not exists inventory_api;
revoke all on schema inventory_api from public, anon, authenticated;
grant usage on schema inventory_api to service_role;

-- SECURITY INVOKER functions execute with the caller's grants. All object names
-- are schema-qualified and search_path is fixed to pg_catalog.
create or replace function inventory_api.read_inventory()
returns table (
    sku text,
    product_name text,
    category text,
    unit_name text,
    on_hand_units integer,
    safety_stock_units integer,
    on_order_units bigint,
    cumulative_cap_units integer
)
language sql
stable
security invoker
set search_path = pg_catalog
as $function$
    select p.sku, p.product_name, p.category, p.unit_name,
           coalesce(s.on_hand_units, 0), coalesce(s.safety_stock_units, 0),
           coalesce(oo.units, 0)::bigint, p.cumulative_cap_units
    from inventory.products as p
    left join inventory.stock as s on s.sku = p.sku
    left join lateral (
        select sum(l.quantity_units)::bigint as units
        from inventory.po_lines as l
        join inventory.purchase_orders as o on o.order_id = l.order_id
        where l.sku = p.sku
          and o.run_id = (select d.run_id from inventory.demo_state as d where d.singleton)
          and o.status = 'sent'
          and o.received_on is null
    ) as oo on true
    where p.active
    order by p.sku
$function$;

create or replace function inventory_api.read_demo_state()
returns table (
    run_id uuid,
    simulated_date date,
    deadline date,
    currency char(3),
    shared_budget numeric,
    budget_reserved numeric
)
language sql
stable
security invoker
set search_path = pg_catalog
as $function$
    select d.run_id, d.simulated_date, d.deadline, d.currency, d.shared_budget,
           coalesce((select sum(o.order_total)
                     from inventory.purchase_orders as o
                     where o.run_id = d.run_id), 0)::numeric(12,2)
    from inventory.demo_state as d
    where d.singleton
$function$;

create or replace function inventory_api.read_supplier_options(p_sku text)
returns table (
    supplier_id text,
    supplier_name text,
    lead_days integer,
    pack_size integer,
    moq_units integer,
    minimum_merchandise numeric,
    ordering_fee numeric,
    shipping_fee numeric,
    free_shipping_threshold numeric,
    price_breaks jsonb
)
language sql
stable
security invoker
set search_path = pg_catalog
as $function$
    select sp.supplier_id, s.supplier_name, sp.lead_days, sp.pack_size,
           sp.moq_units, s.minimum_merchandise, s.ordering_fee,
           s.shipping_fee, s.free_shipping_threshold,
           coalesce(pb.breaks, '[]'::jsonb)
    from inventory.supplier_products as sp
    join inventory.suppliers as s on s.supplier_id = sp.supplier_id
    left join lateral (
        select jsonb_agg(
            jsonb_build_object('minimum_units', b.minimum_units, 'unit_price', b.unit_price)
            order by b.minimum_units
        ) as breaks
        from inventory.price_breaks as b
        where b.supplier_id = sp.supplier_id and b.sku = sp.sku
    ) as pb on true
    where sp.sku = p_sku
    order by sp.supplier_id
$function$;

create or replace function inventory_api.read_sales_history(p_sku text, p_days integer default 90)
returns table (sales_date date, units_sold integer, annotation text)
language plpgsql
stable
security invoker
set search_path = pg_catalog
as $function$
declare
    v_simulated_date date;
begin
    if p_days is null or p_days < 1 or p_days > 180 then
        raise exception using errcode = '22023', message = 'p_days must be between 1 and 180';
    end if;
    select d.simulated_date into v_simulated_date
    from inventory.demo_state as d where d.singleton;
    if not found then
        raise exception using errcode = 'P0001', message = 'demo state is not initialized';
    end if;
    return query
    select h.sales_date, h.units_sold, h.annotation
    from inventory.sales_history as h
    where h.sku = p_sku
      and h.sales_date between v_simulated_date - (p_days - 1) and v_simulated_date
    order by h.sales_date;
end;
$function$;

create or replace function inventory_api.read_supplier_messages(p_scenario text)
returns table (message_id text, supplier_name text, received_on date, message_body text)
language sql
stable
security invoker
set search_path = pg_catalog
as $function$
    select m.message_id, s.supplier_name, m.received_on, m.message_body
    from inventory.supplier_messages as m
    join inventory.suppliers as s on s.supplier_id = m.supplier_id
    where m.scenario = p_scenario
    order by m.message_id
$function$;

create or replace function inventory_api.read_purchase_orders(p_scenario text)
returns table (
    order_id uuid,
    supplier_name text,
    status text,
    merchandise_total numeric,
    ordering_fee numeric,
    shipping_fee numeric,
    order_total numeric,
    created_on date,
    sent_on date,
    due_on date,
    received_on date
)
language sql
stable
security invoker
set search_path = pg_catalog
as $function$
    select o.order_id, s.supplier_name, o.status, o.merchandise_total,
           o.ordering_fee, o.shipping_fee, o.order_total, o.created_on,
           o.sent_on, o.due_on, o.received_on
    from inventory.purchase_orders as o
    join inventory.suppliers as s on s.supplier_id = o.supplier_id
    where o.run_id = (select d.run_id from inventory.demo_state as d where d.singleton)
      and o.scenario = p_scenario
    order by o.created_on, o.order_id
$function$;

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

    -- Lock the single scenario state row first. This serializes draft reservations,
    -- so concurrent calls cannot overspend or exceed cumulative SKU caps.
    select d.* into v_state
    from inventory.demo_state as d
    where d.singleton
    for update;
    if not found then
        raise exception using errcode = 'P0001', message = 'demo state is not initialized';
    end if;

    select s.* into v_supplier
    from inventory.suppliers as s where s.supplier_id = p_supplier_id;
    if not found then
        raise exception using errcode = '22023', message = 'unknown supplier';
    end if;

    -- Validate raw JSON before casting: casts must never silently round fractions.
    for v_element in select e.value from jsonb_array_elements(p_lines) as e(value)
    loop
        if jsonb_typeof(v_element) is distinct from 'object'
           or not (v_element ? 'sku')
           or not (v_element ? 'quantity_units')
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
        'lines', jsonb_agg(
            jsonb_build_object('sku', e.value ->> 'sku',
                               'quantity_units', ((e.value ->> 'quantity_units')::numeric)::integer)
            order by e.value ->> 'sku'
        )
    ) into v_payload
    from jsonb_array_elements(p_lines) as e(value);
    v_payload_hash := md5(v_payload::text);

    select o.* into v_existing
    from inventory.purchase_orders as o
    where o.run_id = v_state.run_id
      and o.supplier_id = p_supplier_id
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

        select p.* into v_product
        from inventory.products as p where p.sku = v_sku and p.active;
        if not found then
            raise exception using errcode = '22023', message = 'SKU is unknown or inactive';
        end if;

        select sp.* into v_offer
        from inventory.supplier_products as sp
        where sp.supplier_id = p_supplier_id and sp.sku = v_sku;
        if not found then
            raise exception using errcode = '22023', message = 'supplier does not offer this SKU';
        end if;
        if v_qty < v_offer.moq_units or mod(v_qty::integer, v_offer.pack_size) <> 0 then
            raise exception using errcode = '22023', message = 'quantity violates supplier MOQ or pack size';
        end if;

        select b.unit_price into v_unit_price
        from inventory.price_breaks as b
        where b.supplier_id = p_supplier_id and b.sku = v_sku
          and b.minimum_units <= v_qty::integer
        order by b.minimum_units desc
        limit 1;
        if not found then
            raise exception using errcode = '22023', message = 'no SQL price is configured for this supplier/SKU quantity';
        end if;

        select coalesce(sum(l.quantity_units), 0)::bigint into v_reserved_units
        from inventory.po_lines as l
        join inventory.purchase_orders as o on o.order_id = l.order_id
        where o.run_id = v_state.run_id and l.sku = v_sku;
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
    v_shipping_fee := case
        when v_supplier.free_shipping_threshold > 0
         and v_merchandise < v_supplier.free_shipping_threshold
        then v_supplier.shipping_fee else 0 end;
    v_order_total := v_merchandise + v_ordering_fee + v_shipping_fee;

    select coalesce(sum(o.order_total), 0)::numeric(12,2) into v_reserved_budget
    from inventory.purchase_orders as o
    where o.run_id = v_state.run_id;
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

create or replace function inventory_api.log_agent_decision(
    p_scenario text, p_evidence jsonb, p_rationale text, p_order_ids uuid[] default '{}'
)
returns uuid
language plpgsql
security invoker
set search_path = pg_catalog
as $function$
declare
    v_run_id uuid;
    v_decision_id uuid;
    v_state inventory.demo_state%rowtype;
begin
    if p_scenario is null or p_scenario not in ('disruption','anomaly','consolidation','budget','injection')
       or p_evidence is null or jsonb_typeof(p_evidence) is distinct from 'object' then
        raise exception using errcode = '22023', message = 'invalid decision scenario or evidence';
    end if;
    select d.* into v_state from inventory.demo_state as d where d.singleton for update;
    if not found then
        raise exception using errcode = 'P0001', message = 'demo state is not initialized';
    end if;
    v_run_id := v_state.run_id;
    if exists (
        select 1 from unnest(coalesce(p_order_ids, '{}'::uuid[])) as requested(order_id)
        left join inventory.purchase_orders as o
          on o.order_id = requested.order_id and o.run_id = v_run_id and o.scenario = p_scenario
        where o.order_id is null
    ) then
        raise exception using errcode = '22023', message = 'decision references an order outside its run or scenario';
    end if;
    insert into inventory.agent_decisions (run_id, scenario, evidence, rationale, order_ids)
    values (v_run_id, p_scenario, p_evidence, coalesce(p_rationale, ''), coalesce(p_order_ids, '{}'::uuid[]))
    returning decision_id into v_decision_id;
    return v_decision_id;
end;
$function$;

-- Admin-only utilities are in a schema that must not be added to PostgREST's
-- exposed schemas and must not be included in the model-facing tool list.
create or replace function inventory_admin.advance_demo_clock(p_new_date date)
returns date
language plpgsql
security invoker
set search_path = pg_catalog
as $function$
declare
    v_state inventory.demo_state%rowtype;
begin
    select d.* into v_state from inventory.demo_state as d where d.singleton for update;
    if not found then
        raise exception using errcode = 'P0001', message = 'demo state is not initialized';
    end if;
    if p_new_date is null or p_new_date < v_state.simulated_date then
        raise exception using errcode = '22023', message = 'simulated clock cannot move backwards';
    end if;
    update inventory.demo_state set simulated_date = p_new_date where singleton;
    return p_new_date;
end;
$function$;

create or replace function inventory_admin.receive_due_orders()
returns jsonb
language plpgsql
security invoker
set search_path = pg_catalog
as $function$
declare
    v_state inventory.demo_state%rowtype;
    v_order_id uuid;
    v_received_ids jsonb := '[]'::jsonb;
begin
    select d.* into v_state from inventory.demo_state as d where d.singleton for update;
    if not found then
        raise exception using errcode = 'P0001', message = 'demo state is not initialized';
    end if;
    for v_order_id in
        select o.order_id
        from inventory.purchase_orders as o
        where o.run_id = v_state.run_id and o.status = 'sent'
          and o.due_on <= v_state.simulated_date
        order by o.due_on, o.order_id
        for update skip locked
    loop
        insert into inventory.stock (sku, on_hand_units, safety_stock_units)
        select l.sku, sum(l.quantity_units)::integer, 0
        from inventory.po_lines as l
        where l.order_id = v_order_id
        group by l.sku
        on conflict (sku) do update
            set on_hand_units = inventory.stock.on_hand_units + excluded.on_hand_units,
                updated_at = now();

        update inventory.purchase_orders
        set status = 'received', received_on = v_state.simulated_date
        where order_id = v_order_id;
        v_received_ids := v_received_ids || jsonb_build_array(v_order_id);
    end loop;
    return jsonb_build_object('received_order_ids', v_received_ids,
                              'received_count', jsonb_array_length(v_received_ids));
end;
$function$;

create or replace function inventory_admin.reset_demo()
returns uuid
language plpgsql
security invoker
set search_path = pg_catalog
as $function$
declare
    v_new_run_id uuid := pg_catalog.gen_random_uuid();
    v_rows integer;
begin
    perform 1 from inventory.demo_state as d where d.singleton for update;
    get diagnostics v_rows = row_count;
    if v_rows = 0 then
        raise exception using errcode = 'P0001', message = 'demo state is not initialized';
    end if;

    -- Only this demo's operational records and mutable stock are reset. Static
    -- catalog, price, sales, message, and checkpoint fixtures are untouched.
    delete from inventory.po_lines;
    delete from inventory.purchase_orders;
    delete from inventory.agent_decisions;

    insert into inventory.stock (sku, on_hand_units, safety_stock_units)
    values
        ('PEN-BLU',80,20), ('NOTE-A5',60,20), ('MARK-SET',70,20), ('PAPER-A4',160,40),
        ('TONER-BLK',20,5), ('CHAIR-ERG',10,2), ('STAPLER-M',30,5), ('FOLDER-LTR',40,10),
        ('ENV-10X',35,10), ('NOTE-STKY',50,10), ('BINDER-2',25,5), ('LABEL-ADDR',40,10)
    on conflict (sku) do update
        set on_hand_units = excluded.on_hand_units,
            safety_stock_units = excluded.safety_stock_units,
            updated_at = now();

    update inventory.demo_state
    set run_id = v_new_run_id, simulated_date = date '2026-03-01',
        deadline = date '2026-03-15', currency = 'USD', shared_budget = 20000.00
    where singleton;
    return v_new_run_id;
end;
$function$;

-- SECURITY INVOKER requires the caller (service_role) to hold underlying
-- table privileges. Clear inherited/direct grants in this private schema,
-- then restore only the read and mutation rights required by these functions.
-- This does not make inventory tables API endpoints: the schema must remain
-- unexposed through PostgREST. These rights are held by the trusted backend's
-- service_role and are not given to the model as a database connection.
revoke all privileges on all tables in schema inventory from service_role;
-- The read RPCs and order/receipt checks need SELECT on the listed tables.
-- No RPC scans agent_decisions; log_agent_decision's RETURNING clause needs
-- SELECT only on decision_id, while reset_demo deletes rows without reading columns.
grant select on inventory.suppliers, inventory.products, inventory.supplier_products,
    inventory.price_breaks, inventory.stock, inventory.sales_history,
    inventory.supplier_messages, inventory.demo_state, inventory.purchase_orders,
    inventory.po_lines to service_role;
grant select (decision_id) on inventory.agent_decisions to service_role;
-- Exact write allowlist by table. UPDATE on demo_state and purchase_orders is
-- also required for SELECT ... FOR UPDATE in the invoker functions.
-- stock: receive_due_orders/reset_demo upsert; demo_state: clock/reset update;
-- purchase_orders: draft insert, send/receive update, reset delete;
-- po_lines: draft insert and reset delete; agent_decisions: log insert/reset delete.
grant insert, update on inventory.stock to service_role;
grant update on inventory.demo_state to service_role;
grant insert, update, delete on inventory.purchase_orders to service_role;
grant insert, delete on inventory.po_lines to service_role;
grant insert, delete on inventory.agent_decisions to service_role;

revoke execute on all functions in schema inventory_api from public, anon, authenticated;
revoke execute on all functions in schema inventory_admin from public, anon, authenticated;
alter default privileges in schema inventory_api revoke execute on functions from public, anon, authenticated;
alter default privileges in schema inventory_admin revoke execute on functions from public, anon, authenticated;

-- Model-facing allowlist: grant only these exact RPCs to service_role.
grant execute on function inventory_api.read_inventory() to service_role;
grant execute on function inventory_api.read_demo_state() to service_role;
grant execute on function inventory_api.read_supplier_options(text) to service_role;
grant execute on function inventory_api.read_sales_history(text, integer) to service_role;
grant execute on function inventory_api.read_supplier_messages(text) to service_role;
grant execute on function inventory_api.read_purchase_orders(text) to service_role;
grant execute on function inventory_api.create_order_draft(text, text, text, jsonb) to service_role;
grant execute on function inventory_api.send_simulated_order(uuid) to service_role;
grant execute on function inventory_api.log_agent_decision(text, jsonb, text, uuid[]) to service_role;

-- Operator-only grants. These functions are not in inventory_api and the
-- inventory_admin schema must remain absent from PostgREST's exposed schemas.
grant execute on function inventory_admin.advance_demo_clock(date) to service_role;
grant execute on function inventory_admin.receive_due_orders() to service_role;
grant execute on function inventory_admin.reset_demo() to service_role;

commit;

