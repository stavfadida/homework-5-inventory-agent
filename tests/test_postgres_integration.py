"""Integration tests against only the explicit empty TEST_DATABASE_URL."""

from concurrent.futures import ThreadPoolExecutor
import json
import time

import pytest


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


def test_send_is_idempotent_and_receipt_is_due_only(stage1_test_db):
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
                cur.execute("select inventory_admin.receive_due_orders()")
                assert cur.fetchone()[0]["received_count"] == 1
                cur.execute("select inventory_admin.receive_due_orders()")
                assert cur.fetchone()[0]["received_count"] == 0
        finally:
            conn.rollback()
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
