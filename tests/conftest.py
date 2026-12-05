"""Opt-in disposable PostgreSQL database bootstrap for integration tests.

No connection is attempted unless TEST_DATABASE_URL is explicitly present.
The target must be empty and owned through a postgres login; this fixture
refuses an existing Stage 1 or public Homework 4 schema before any writes.
"""

from pathlib import Path
import os

import pytest


@pytest.fixture(scope="session")
def stage1_test_db():
    uri = os.environ.get("TEST_DATABASE_URL")
    if not uri:
        pytest.skip("TEST_DATABASE_URL is unset; PostgreSQL integration tests are opt-in")
    psycopg = pytest.importorskip("psycopg")
    root = Path(__file__).resolve().parents[1]
    migration_paths = [
        root / "supabase/migrations/20261129214819_stage1_inventory_base.sql",
        root / "supabase/migrations/20261129223538_stage1_inventory_checkpoints_3_2_1_preserve_hw4.sql",
        root / "supabase/migrations/20261129224356_stage1_inventory_orders_and_controls.sql",
        root / "supabase/migrations/20261130002429_stage2_scheduled_receipts.sql",
        root / "supabase/migrations/20261203203611_task2_sales_continue_over_time.sql",
        root / "supabase/migrations/20261204100000_task3_random_supplier_messages.sql",
        root / "supabase/migrations/20261204105713_task5_cancel_purchase_orders.sql",
        root / "supabase/migrations/20261205220000_task5_remove_legacy_order_lifecycle_check.sql",
    ]
    conn = psycopg.connect(uri, autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute("select current_user")
            if cur.fetchone()[0] != "postgres":
                raise RuntimeError("TEST_DATABASE_URL must connect as postgres to an isolated empty Supabase test database")
            cur.execute("select count(*) from pg_roles where rolname in ('anon','authenticated','service_role')")
            if cur.fetchone()[0] != 3:
                raise RuntimeError("TEST_DATABASE_URL must have the anon, authenticated, and service_role API roles")
            cur.execute("""
                select n.nspname, c.relname
                from pg_class c join pg_namespace n on n.oid=c.relnamespace
                where n.nspname not in (
                    'pg_catalog','information_schema','auth','storage','realtime',
                    'extensions','vault','net','graphql','graphql_public',
                    'supabase_migrations','pgsodium','_analytics','_realtime'
                )
                  and c.relkind in ('r','p','v','m','f','S')
                  and not exists (
                      select 1 from pg_depend d
                      where d.classid='pg_class'::regclass and d.objid=c.oid and d.deptype='e'
                  )
            """)
            existing = cur.fetchall()
            if existing:
                raise RuntimeError("TEST_DATABASE_URL is not empty for this exercise; refusing to run migrations")

            # A schema with no relations is invisible to the relation check
            # above, but would collide with the migration chain after the
            # synthetic public checkpoint tables have been created. Refuse all
            # application schemas up front, before the fixture writes anything.
            cur.execute("""
                select nspname
                from pg_catalog.pg_namespace
                where nspname in (
                    'inventory', 'inventory_checkpoints',
                    'inventory_api', 'inventory_admin'
                )
            """)
            existing_schemas = [row[0] for row in cur.fetchall()]
            if existing_schemas:
                raise RuntimeError(
                    "TEST_DATABASE_URL already has Stage 1 schemas; refusing to initialize: "
                    + ", ".join(existing_schemas)
                )

            # Simulate the four pre-existing Homework 4 checkpoint table names
            # on this isolated empty database so Migration 2's preserve-and-copy
            # preflight can run exactly as designed.
            cur.execute("""
                create table public.checkpoint_migrations (
                    v integer not null, constraint checkpoint_migrations_pkey primary key (v));
                create table public.checkpoints (
                    thread_id text not null, checkpoint_ns text not null default ''::text,
                    checkpoint_id text not null, parent_checkpoint_id text, type text,
                    checkpoint jsonb not null, metadata jsonb not null default '{}'::jsonb,
                    constraint checkpoints_pkey primary key (thread_id, checkpoint_ns, checkpoint_id));
                create index checkpoints_thread_id_idx on public.checkpoints using btree (thread_id);
                create table public.checkpoint_blobs (
                    thread_id text not null, checkpoint_ns text not null default ''::text,
                    channel text not null, version text not null, type text not null, blob bytea,
                    constraint checkpoint_blobs_pkey primary key (thread_id, checkpoint_ns, channel, version));
                create index checkpoint_blobs_thread_id_idx on public.checkpoint_blobs using btree (thread_id);
                create table public.checkpoint_writes (
                    thread_id text not null, checkpoint_ns text not null default ''::text,
                    checkpoint_id text not null, task_id text not null, idx integer not null,
                    channel text not null, type text, blob bytea not null, task_path text not null default ''::text,
                    constraint checkpoint_writes_pkey primary key (thread_id, checkpoint_ns, checkpoint_id, task_id, idx));
                create index checkpoint_writes_thread_id_idx on public.checkpoint_writes using btree (thread_id);
            """)
        for path in migration_paths:
            with conn.cursor() as cur:
                cur.execute(path.read_text(encoding="utf-8"), prepare=False)
        yield uri
    finally:
        conn.close()
