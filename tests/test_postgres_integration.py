"""Integration tests against only the explicit empty TEST_DATABASE_URL."""

from concurrent.futures import ThreadPoolExecutor
import json
import time
from datetime import date
from decimal import Decimal

import pytest
from inventory_agent.service import InventoryService


def rpc(cur, name, scenario, supplier, key, lines):
    cur.execute(
        "select inventory_api.create_order_draft(%s,%s,%s,%s::jsonb)",
        (scenario, supplier, key, json.dumps(lines)),
    )
    return cur.fetchone()[0]


def reset(conn):
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("set local role service_role")
            cur.execute("select inventory_admin.reset_demo()")


class _PostgresRPCResponse:
    def __init__(self, data):
        self.data = data


class _PostgresRPCRequest:
    def __init__(self, conn, schema, name, params):
        self.conn, self.schema, self.name, self.params = conn, schema, name, params

    def execute(self):
        if self.schema != "inventory_api":
            raise AssertionError(f"Unexpected RPC schema: {self.schema}")
        with self.conn.cursor() as cur:
            if self.name == "read_demo_state":
                cur.execute("select * from inventory_api.read_demo_state()")
            elif self.name == "read_sales_history":
                cur.execute("select * from inventory_api.read_sales_history(%s,%s)",
                            (self.params["p_sku"], self.params["p_days"]))
            else:
                raise AssertionError(f"Unexpected RPC: {self.name}")
            columns = [column.name for column in cur.description]
            rows = [dict(zip(columns, row)) for row in cur.fetchall()]
        return _PostgresRPCResponse(rows)


class _PostgresRPCSchema:
    def __init__(self, conn, schema):
        self.conn, self.schema = conn, schema

    def rpc(self, name, params=None):
        return _PostgresRPCRequest(self.conn, self.schema, name, params or {})


class _PostgresRPCClient:
    """Minimal adapter that routes InventoryService reads to real test-DB RPCs."""

    def __init__(self, conn):
        self.conn = conn

    def schema(self, schema):
        return _PostgresRPCSchema(self.conn, schema)


def test_estimate_demand_march_10_uses_simulated_sales_and_excludes_unmet(stage1_test_db):
    """Run the real service and RPCs in an isolated DB, then roll back all setup."""
    import psycopg

    conn = psycopg.connect(stage1_test_db)
    try:
        conn.execute("begin")
        with conn.cursor() as cur:
            cur.execute("set local role service_role")
            cur.execute("select inventory_admin.reset_demo()")
            cur.execute("select inventory_admin.advance_demo_clock(date '2026-03-10')")
            cur.execute("""select units_sold, units_unmet from inventory.sales_history
                           where sku='PAPER-A4' and sales_date=date '2026-03-09'""")
            assert cur.fetchone() == (0, 20)
            cur.execute("""select count(*) from inventory.sales_history
                           where sku='PAPER-A4'
                             and sales_date between date '2026-03-02' and date '2026-03-09'
                             and is_simulated""")
            assert cur.fetchone()[0] == 8

        client = _PostgresRPCClient(conn)
        service = InventoryService(client)
        estimate = service.estimate_demand("PAPER-A4")
        assert estimate["window_start"] == "2025-12-10"
        assert estimate["window_end"] == "2026-03-09"
        assert estimate["days"] == 90
        assert estimate["observed_days"] == 90

        rpc_rows = client.schema("inventory_api").rpc(
            "read_sales_history", {"p_sku": "PAPER-A4", "p_days": 90}
        ).execute().data
        dates = [row["sales_date"] for row in rpc_rows]
        assert len(rpc_rows) == 90
        assert min(dates) == date(2025, 12, 10)
        assert max(dates) == date(2026, 3, 9)
        assert date(2026, 3, 10) not in dates
        assert all("units_unmet" not in row for row in rpc_rows)
        march_9 = next(row for row in rpc_rows if row["sales_date"] == date(2026, 3, 9))
        assert march_9["units_sold"] == 0

        # A 90-unit change to a simulated sale changes the real service result
        # by one daily unit, proving new rows reach the estimate.
        with conn.cursor() as cur:
            cur.execute("""update inventory.sales_history
                           set units_sold=units_sold+90
                           where sku='PAPER-A4' and sales_date=date '2026-03-02'""")
        with_simulated_sale = service.estimate_demand("PAPER-A4")
        assert Decimal(with_simulated_sale["daily_demand"]) == Decimal(estimate["daily_demand"]) + 1

        # Changing only unmet demand in the test transaction has no effect on
        # estimates because the RPC exposes actual units_sold, not units_unmet.
        with conn.cursor() as cur:
            cur.execute("""update inventory.sales_history
                           set units_unmet=units_unmet+900
                           where sku='PAPER-A4' and sales_date=date '2026-03-09'""")
        after_unmet_change = service.estimate_demand("PAPER-A4")
        assert after_unmet_change["daily_demand"] == with_simulated_sale["daily_demand"]
    finally:
        conn.rollback()
        conn.close()


def test_rpc_validation_idempotency_and_rollback(stage1_test_db):
    import psycopg

    conn = psycopg.connect(stage1_test_db)
    try:
        reset(conn)
        conn.execute("begin")
        with conn.cursor() as cur:
            cur.execute("set local role service_role")
            cur.execute("savepoint before_invalid")
            with pytest.raises(psycopg.Error, match="cumulative SKU cap"):
                rpc(cur, "create_order_draft", "budget", "desk", "invalid-moq",
                    [{"sku": "PEN-BLU", "quantity_units": 15}])
            cur.execute("rollback to savepoint before_invalid")
            cur.execute("release savepoint before_invalid")

            cur.execute("savepoint before_extreme_quantity")
            with pytest.raises(psycopg.Error):
                rpc(cur, "create_order_draft", "injection", "north", "injection-10000",
                    [{"sku": "PAPER-A4", "quantity_units": 10000}])
            cur.execute("rollback to savepoint before_extreme_quantity")
            cur.execute("release savepoint before_extreme_quantity")

            first = rpc(cur, "create_order_draft", "consolidation", "desk", "same-key",
                        [{"sku": "PEN-BLU", "quantity_units": 100},
                         {"sku": "NOTE-A5", "quantity_units": 100},
                         {"sku": "MARK-SET", "quantity_units": 100}])
            replay = rpc(cur, "create_order_draft", "consolidation", "desk", "same-key",
                         [{"sku": "MARK-SET", "quantity_units": 100},
                          {"sku": "PEN-BLU", "quantity_units": 100},
                          {"sku": "NOTE-A5", "quantity_units": 100}])
            assert first["order_id"] == replay["order_id"]
            assert replay["idempotent_replay"] is True
            cur.execute("select count(*) from inventory.purchase_orders")
            assert cur.fetchone()[0] == 1

            # The cap applies across independently valid split drafts, including
            # the required two 700-unit requests (1,400 > 1,200 cumulative cap).
            cur.execute("select inventory_admin.reset_demo()")
            rpc(cur, "create_order_draft", "disruption", "north", "cap-first",
                [{"sku": "PAPER-A4", "quantity_units": 700}])
            cur.execute("savepoint before_cap_violation")
            with pytest.raises(psycopg.Error, match="cumulative SKU cap"):
                rpc(cur, "create_order_draft", "disruption", "north", "cap-second",
                    [{"sku": "PAPER-A4", "quantity_units": 700}])
            cur.execute("rollback to savepoint before_cap_violation")
            cur.execute("release savepoint before_cap_violation")
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("select count(*) from inventory.purchase_orders")
            assert cur.fetchone()[0] == 0
    finally:
        conn.close()


def test_send_is_idempotent_and_due_order_is_received_on_clock_advance(stage1_test_db):
    import psycopg

    conn = psycopg.connect(stage1_test_db)
    try:
        reset(conn)
        conn.execute("begin")
        try:
            with conn.cursor() as cur:
                cur.execute("set local role service_role")
                order = rpc(cur, "create_order_draft", "disruption", "west", "send-test",
                            [{"sku": "PAPER-A4", "quantity_units": 100}])
                oid = order["order_id"]
                cur.execute("select inventory_api.send_simulated_order(%s)", (oid,))
                sent = cur.fetchone()[0]
                cur.execute("select inventory_api.send_simulated_order(%s)", (oid,))
                replay = cur.fetchone()[0]
                assert sent["status"] == replay["status"] == "sent"
                assert replay["idempotent_replay"] is True
                cur.execute("select inventory_admin.receive_due_orders()")
                assert cur.fetchone()[0]["received_count"] == 0
                cur.execute("select inventory_admin.advance_demo_clock(date '2026-03-04')")
                cur.execute("select status, received_on from inventory.purchase_orders where order_id=%s", (oid,))
                assert cur.fetchone() == ("received", date(2026, 3, 4))
                cur.execute("select inventory_admin.receive_due_orders()")
                assert cur.fetchone()[0]["received_count"] == 0
        finally:
            conn.rollback()
    finally:
        conn.close()


def test_cancel_sent_order_releases_reservations_and_prevents_receipt(stage1_test_db):
    import psycopg

    conn = psycopg.connect(stage1_test_db)
    try:
        conn.execute("begin")
        with conn.cursor() as cur:
            cur.execute("set local role service_role")
            cur.execute("select inventory_admin.reset_demo()")
            cur.execute("update inventory.demo_state set shared_budget=560 where singleton")
            cur.execute("update inventory.products set cumulative_cap_units=100 where sku='PAPER-A4'")

            west_order = rpc(cur, "create_order_draft", "disruption", "west", "sent-west",
                             [{"sku": "PAPER-A4", "quantity_units": 100}])
            order_id = west_order["order_id"]
            cur.execute("select inventory_api.send_simulated_order(%s)", (order_id,))
            assert cur.fetchone()[0]["status"] == "sent"

            # A sent order whose due date is today remains cancellable; the
            # assignment does not impose an additional due-date restriction.
            cur.execute("update inventory.purchase_orders set due_on=date '2026-03-01' where order_id=%s",
                        (order_id,))
            cur.execute("select order_id, scenario, supplier_id, message_supplier_id, status, sku "
                        "from inventory_api.read_order_cancellation_details(%s, %s, %s)",
                        (order_id, "disruption", "msg-disruption-north"))
            assert cur.fetchall() == [(order_id, "disruption", "west", "north", "sent", "PAPER-A4")]

            cur.execute("select inventory_api.cancel_simulated_order(%s)", (order_id,))
            cancelled = cur.fetchone()[0]
            assert cancelled == {
                "order_id": order_id, "status": "cancelled",
                "cancelled_on": "2026-03-01", "idempotent_replay": False,
            }
            cur.execute("select on_order_units from inventory_api.read_inventory() where sku='PAPER-A4'")
            assert cur.fetchone()[0] == 0

            # The cancelled West order no longer reserves the $560 budget or
            # 100-unit cumulative SKU cap, so a North draft fits both limits.
            replacement = rpc(cur, "create_order_draft", "disruption", "north", "replacement-north",
                              [{"sku": "PAPER-A4", "quantity_units": 100}])
            assert replacement["status"] == "draft"

            cur.execute("select inventory_admin.advance_demo_clock(date '2026-03-04')")
            cur.execute("select status, received_on from inventory.purchase_orders where order_id=%s",
                        (order_id,))
            assert cur.fetchone() == ("cancelled", None)
            cur.execute("select on_hand_units from inventory.stock where sku='PAPER-A4'")
            assert cur.fetchone()[0] == 100
        conn.rollback()
    finally:
        conn.close()


def test_clock_advance_records_seed_pattern_without_overwriting_seed_row(stage1_test_db):
    import psycopg

    conn = psycopg.connect(stage1_test_db)
    try:
        reset(conn)
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("set local role service_role")
                cur.execute("select units_sold from inventory.sales_history where sku='PAPER-A4' and sales_date='2026-03-01'")
                seeded = cur.fetchone()[0]
                cur.execute("select inventory_admin.advance_demo_clock(date '2026-03-08')")
                cur.execute("""select sales_date, coalesce(simulated_units_sold, units_sold), units_unmet
                               from inventory.sales_history where sku='PAPER-A4'
                               and sales_date between '2026-03-01' and '2026-03-07' order by sales_date""")
                rows = cur.fetchall()
                assert [r[1] for r in rows] == [20, 20, 20, 22, 20, 20, 18]
                assert sum(r[1] for r in rows) == 140
                assert all(r[2] == 0 for r in rows)
                assert rows[0][1] == seeded
                cur.execute("select on_hand_units from inventory.stock where sku='PAPER-A4'")
                assert cur.fetchone()[0] == 20
                cur.execute("select count(*) from inventory.sales_history where sales_date between '2026-03-01' and '2026-03-07'")
                assert cur.fetchone()[0] == 12 * 7
    finally:
        conn.close()


def test_stockout_records_unmet_demand_without_negative_inventory(stage1_test_db):
    import psycopg

    conn = psycopg.connect(stage1_test_db)
    try:
        reset(conn)
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("set local role service_role")
                cur.execute("select inventory_admin.advance_demo_clock(date '2026-03-08')")
                cur.execute("select inventory_admin.advance_demo_clock(date '2026-03-10')")
                cur.execute("select units_sold, units_unmet from inventory.sales_history where sku='PAPER-A4' and sales_date='2026-03-08'")
                assert cur.fetchone() == (20, 0)
                cur.execute("select units_sold, units_unmet from inventory.sales_history where sku='PAPER-A4' and sales_date='2026-03-09'")
                assert cur.fetchone() == (0, 20)
                cur.execute("select on_hand_units from inventory.stock where sku='PAPER-A4'")
                assert cur.fetchone()[0] == 0
                cur.execute("select min(on_hand_units) from inventory.stock")
                assert cur.fetchone()[0] >= 0
    finally:
        conn.close()


def test_due_delivery_is_received_before_same_day_sales(stage1_test_db):
    import psycopg

    conn = psycopg.connect(stage1_test_db)
    try:
        reset(conn)
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("set local role service_role")
                cur.execute("update inventory.stock set on_hand_units=75 where sku='PAPER-A4'")
                order = rpc(cur, "create_order_draft", "disruption", "west", "same-day-delivery",
                            [{"sku": "PAPER-A4", "quantity_units": 30}])
                cur.execute("select inventory_api.send_simulated_order(%s)", (order["order_id"],))
                cur.execute("select inventory_admin.advance_demo_clock(date '2026-03-04')")
                cur.execute("select on_hand_units from inventory.stock where sku='PAPER-A4'")
                assert cur.fetchone()[0] == 45
                cur.execute("select inventory_admin.advance_demo_clock(date '2026-03-05')")
                cur.execute("select units_sold, units_unmet from inventory.sales_history where sku='PAPER-A4' and sales_date='2026-03-04'")
                assert cur.fetchone() == (22, 0)
                cur.execute("select on_hand_units from inventory.stock where sku='PAPER-A4'")
                assert cur.fetchone()[0] == 23
    finally:
        conn.close()


def test_sales_continue_past_deadline_and_demand_window_uses_completed_days(stage1_test_db):
    import psycopg

    conn = psycopg.connect(stage1_test_db)
    try:
        reset(conn)
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("set local role service_role")
                cur.execute("select inventory_admin.advance_demo_clock(date '2026-03-18')")
                cur.execute("select simulated_date, deadline from inventory.demo_state where singleton")
                assert cur.fetchone() == (date(2026, 3, 18), date(2026, 3, 15))
                cur.execute("select count(*) from inventory.sales_history where sku='PAPER-A4' and sales_date between '2026-03-16' and '2026-03-17'")
                assert cur.fetchone()[0] == 2
        reset(conn)
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("set local role service_role")
                cur.execute("select inventory_admin.advance_demo_clock(date '2026-03-10')")
                cur.execute("select min(sales_date), max(sales_date), count(*) from inventory_api.read_sales_history('PAPER-A4', 90)")
                assert cur.fetchone() == (date(2025, 12, 10), date(2026, 3, 9), 90)
    finally:
        conn.close()


def test_concurrent_drafts_serialize_shared_budget(stage1_test_db):
    """Hold the state-row lock, wait for a second transaction, then release it."""
    import psycopg

    reset_conn = psycopg.connect(stage1_test_db)
    reset(reset_conn)
    reset_conn.close()
    first = psycopg.connect(stage1_test_db)
    second_pid: list[int] = []
    try:
        first.execute("begin")
        first.execute("set local role service_role")
        first_json = rpc(first, "create_order_draft", "budget", "tech", "concurrent-toner",
                         [{"sku": "TONER-BLK", "quantity_units": 100}])
        assert first_json["order_total"] == 11430

        def contender():
            with psycopg.connect(stage1_test_db) as second:
                second_pid.append(second.info.backend_pid)
                with second.cursor() as cur:
                    cur.execute("set role service_role")
                    return rpc(cur, "create_order_draft", "budget", "tech", "concurrent-chair",
                               [{"sku": "CHAIR-ERG", "quantity_units": 50}])

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(contender)
            deadline = time.monotonic() + 10
            while not second_pid and time.monotonic() < deadline:
                time.sleep(0.02)
            did_start = bool(second_pid)
            saw_lock_wait = False
            if did_start:
                with psycopg.connect(stage1_test_db) as monitor, monitor.cursor() as cur:
                    while time.monotonic() < deadline:
                        cur.execute("select wait_event_type from pg_stat_activity where pid=%s", (second_pid[0],))
                        row = cur.fetchone()
                        if row and row[0] == "Lock":
                            saw_lock_wait = True
                            break
                        time.sleep(0.02)
            first.commit()
            with pytest.raises(psycopg.Error, match="budget"):
                future.result(timeout=10)
            assert did_start, "second database session did not start"
            assert saw_lock_wait, "contending RPC did not wait for the shared scenario lock"
    finally:
        try:
            first.rollback()
        finally:
            first.close()
        cleanup = psycopg.connect(stage1_test_db)
        try:
            reset(cleanup)
        finally:
            cleanup.close()


def test_clock_supplier_messages_are_seeded_scoped_and_leave_master_data_unchanged(stage1_test_db):
    """Exercise the actual migration trigger and RPC in the isolated database."""
    import psycopg

    with psycopg.connect(stage1_test_db) as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("set local role service_role")
                cur.execute("select inventory_admin.reset_demo()")
                cur.execute("""select supplier_id, supplier_name, minimum_merchandise,
                                      ordering_fee, shipping_fee, free_shipping_threshold
                               from inventory.suppliers order by supplier_id""")
                supplier_master_before = cur.fetchall()
                cur.execute("""select supplier_id, sku, lead_days from inventory.supplier_products
                               order by supplier_id, sku""")
                offers_before = cur.fetchall()
                cur.execute("""select supplier_id, sku, minimum_units, unit_price
                               from inventory.price_breaks order by supplier_id, sku, minimum_units""")
                prices_before = cur.fetchall()

                cur.execute("select inventory_admin.advance_demo_clock(date '2026-03-10')")
                cur.execute("""select m.message_id, m.scenario, m.supplier_id, m.received_on,
                                      m.message_body, s.supplier_name
                               from inventory.supplier_messages m
                               join inventory.suppliers s using (supplier_id)
                               where m.message_id like 'msg-random-%'
                               order by m.received_on, m.message_id""")
                first_run = cur.fetchall()
                assert first_run
                assert all(date(2026, 3, 1) <= row[3] <= date(2026, 3, 10) for row in first_run)
                assert all(row[2] in {offer[0] for offer in offers_before} for row in first_run)
                assert {row[1] for row in first_run} >= {"disruption", "budget", "consolidation"}

                # Every scenario read exposes clock-generated notices while static
                # fixture messages remain scoped to their original scenario.
                cur.execute("select * from inventory_api.read_supplier_messages('injection')")
                injection_view = cur.fetchall()
                assert len([row for row in injection_view if row[0].startswith("msg-random-")]) == len(first_run)
                assert any(row[0] == "msg-injection-north" for row in injection_view)

                cur.execute("select inventory_admin.reset_demo()")
                cur.execute("select count(*) from inventory.supplier_messages where message_id like 'msg-random-%'")
                assert cur.fetchone()[0] == 0
                cur.execute("select inventory_admin.advance_demo_clock(date '2026-03-10')")
                cur.execute("""select m.message_id, m.scenario, m.supplier_id, m.received_on,
                                      m.message_body, s.supplier_name
                               from inventory.supplier_messages m
                               join inventory.suppliers s using (supplier_id)
                               where m.message_id like 'msg-random-%'
                               order by m.received_on, m.message_id""")
                assert cur.fetchall() == first_run

                cur.execute("""select supplier_id, supplier_name, minimum_merchandise,
                                      ordering_fee, shipping_fee, free_shipping_threshold
                               from inventory.suppliers order by supplier_id""")
                assert cur.fetchall() == supplier_master_before
                cur.execute("""select supplier_id, sku, lead_days from inventory.supplier_products
                               order by supplier_id, sku""")
                assert cur.fetchall() == offers_before
                cur.execute("""select supplier_id, sku, minimum_units, unit_price
                               from inventory.price_breaks order by supplier_id, sku, minimum_units""")
                assert cur.fetchall() == prices_before
