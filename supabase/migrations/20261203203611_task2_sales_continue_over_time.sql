-- Task 2: sales are generated as the operator advances the simulated date.
-- Existing seeded observations are retained. March 1's simulated sale is an
-- overlay on its already-seeded row; subsequent simulated dates are new rows.
begin;

alter table inventory.sales_history
    add column simulated_units_sold integer check (simulated_units_sold >= 0),
    add column units_unmet integer not null default 0 check (units_unmet >= 0),
    add column is_simulated boolean not null default false;

-- The deadline remains a planning datum; clock simulation may continue past it.
do $block$
declare
    v_constraint text;
begin
    select c.conname into v_constraint
    from pg_catalog.pg_constraint c
    where c.conrelid = 'inventory.demo_state'::regclass
      and c.contype = 'c'
      and pg_catalog.pg_get_constraintdef(c.oid) ilike '%deadline%simulated_date%';
    if v_constraint is null then
        raise exception 'Could not find the demo_state deadline constraint';
    end if;
    execute pg_catalog.format('alter table inventory.demo_state drop constraint %I', v_constraint);
end;
$block$;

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
    select h.sales_date, coalesce(h.simulated_units_sold, h.units_sold), h.annotation
    from inventory.sales_history as h
    where h.sku = p_sku
      and h.sales_date >= v_simulated_date - p_days
      and h.sales_date < v_simulated_date
    order by h.sales_date;
end;
$function$;

create or replace function inventory_admin.advance_demo_clock(p_new_date date)
returns date
language plpgsql
security invoker
set search_path = pg_catalog
as $function$
declare
    v_state inventory.demo_state%rowtype;
    v_day date;
    v_sku text;
    v_demand integer;
    v_available integer;
    v_sold integer;
    v_unmet integer;
begin
    select d.* into v_state from inventory.demo_state as d where d.singleton for update;
    if not found then
        raise exception using errcode = 'P0001', message = 'demo state is not initialized';
    end if;
    if p_new_date is null or p_new_date < v_state.simulated_date then
        raise exception using errcode = '22023', message = 'simulated clock cannot move backwards';
    end if;

    -- The current date is today before sales; process each date up to, but not
    -- including, the target. The existing receipt function runs before sales.
    v_day := v_state.simulated_date;
    while v_day < p_new_date loop
        update inventory.demo_state set simulated_date = v_day where singleton;
        perform inventory_admin.receive_due_orders();

        for v_sku in select p.sku from inventory.products as p where p.active order by p.sku loop
            if v_sku = 'PAPER-A4' then
                v_demand := case extract(isodow from v_day)::integer
                    when 1 then 20 when 2 then 20 when 3 then 22 when 4 then 20
                    when 5 then 20 when 6 then 18 else 20 end;
            else
                v_demand := case extract(isodow from v_day)::integer
                    when 1 then 18 when 2 then 20 when 3 then 21 when 4 then 19
                    when 5 then 17 when 6 then 7 else 5 end
                    + ((v_day - date '2025-09-03' + 1) % 4);
            end if;

            select s.on_hand_units into v_available
            from inventory.stock as s where s.sku = v_sku for update;
            if not found then
                raise exception 'Stock row missing for active SKU %', v_sku;
            end if;
            v_sold := least(v_available, v_demand);
            v_unmet := v_demand - v_sold;
            update inventory.stock set on_hand_units = on_hand_units - v_sold,
                updated_at = pg_catalog.now() where sku = v_sku;

            if v_day = date '2026-03-01' then
                -- Preserve original seeded units_sold while recording the
                -- actually sold portion for this run on the existing row.
                update inventory.sales_history
                set simulated_units_sold = v_sold, units_unmet = v_unmet
                where sku = v_sku and sales_date = v_day;
                if not found then raise exception 'Seed row missing for % on %', v_sku, v_day; end if;
            else
                insert into inventory.sales_history
                    (sku, sales_date, units_sold, units_unmet, is_simulated)
                values (v_sku, v_day, v_sold, v_unmet, true);
            end if;
        end loop;
        v_day := v_day + 1;
    end loop;

    -- Receive orders due on the target date as well, before the next advance
    -- can process that date's sales. No target-date sales are recorded yet.
    update inventory.demo_state set simulated_date = p_new_date where singleton;
    perform inventory_admin.receive_due_orders();
    return p_new_date;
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

    delete from inventory.sales_history where is_simulated;
    update inventory.sales_history
    set simulated_units_sold = null, units_unmet = 0
    where sales_date = date '2026-03-01' and simulated_units_sold is not null;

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

grant update, insert, delete on inventory.sales_history to service_role;
grant execute on function inventory_admin.advance_demo_clock(date) to service_role;
grant execute on function inventory_admin.reset_demo() to service_role;

commit;
