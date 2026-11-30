-- PROPOSAL ONLY - NOT APPLIED
-- Frozen from langgraph-checkpoint-postgres==3.2.1, source commit
-- 08a2016953789a4f579b4d36bd1967941ec62012.
-- The package MIGRATIONS array has entries 0..9. Fresh inspection found the
-- existing Homework 4 public checkpoint tables empty and checkpoint_migrations
-- has no version rows. Homework 4 calls PostgresSaver.setup() against the public
-- table names, so these existing objects remain in public and are not altered.
-- This migration creates a separate, version-matched set in inventory_checkpoints.
--
-- Preflight observed zero source rows in all four tables. Their columns,
-- nullability/defaults, primary keys and
-- thread_id indexes match the package's final 3.2.1 schema. In particular,
-- blobs.blob is nullable and writes.task_path is NOT NULL DEFAULT ''.
-- The public source tables remain untouched. The new inventory_checkpoints
-- tables are created from the verified 3.2.1 schema and receive versions 0..9.
--
-- The migration locks and rechecks the public source tables, then creates a
-- separate schema copy in one transaction. If any precondition fails or a
-- destination name is occupied, it aborts without committing partial work.
-- Apply via Supabase apply_migration only after review. Save this SQL locally
-- and record the migration version returned by Supabase alongside this file.

begin;

lock table public.checkpoint_migrations,
           public.checkpoints,
           public.checkpoint_blobs,
           public.checkpoint_writes
    in access exclusive mode;

-- Capture Homework 4's current counts and version records so the postflight
-- can prove the public objects were preserved, even if they are populated.
create temporary table stage1_checkpoint_public_snapshot (
    table_name text primary key,
    row_count bigint not null,
    versions integer[]
) on commit drop;

insert into pg_temp.stage1_checkpoint_public_snapshot(table_name,row_count,versions)
select 'checkpoint_migrations', count(*), array_agg(v order by v)
from public.checkpoint_migrations
union all
select 'checkpoints', count(*), null::integer[] from public.checkpoints
union all
select 'checkpoint_blobs', count(*), null::integer[] from public.checkpoint_blobs
union all
select 'checkpoint_writes', count(*), null::integer[] from public.checkpoint_writes;

do $preflight$
declare
    v_mismatch_count integer;
begin
    if to_regnamespace('inventory_checkpoints') is not null
       and (
           to_regclass('inventory_checkpoints.checkpoint_migrations') is not null
        or to_regclass('inventory_checkpoints.checkpoints') is not null
        or to_regclass('inventory_checkpoints.checkpoint_blobs') is not null
        or to_regclass('inventory_checkpoints.checkpoint_writes') is not null
       ) then
        raise exception 'Checkpoint destination name collision; aborting';
    end if;

    -- Compare every column (order, exact built-in type, nullability, default)
    -- against the pinned 3.2.1 final schema, including absence of extra cols.
    with expected(table_name, ordinal_position, column_name, column_type,
                  is_nullable, column_default) as (values
        ('checkpoint_migrations',1,'v','integer','NO',null::text),
        ('checkpoints',1,'thread_id','text','NO',null::text),
        ('checkpoints',2,'checkpoint_ns','text','NO',chr(39)||chr(39)||'::text'),
        ('checkpoints',3,'checkpoint_id','text','NO',null::text),
        ('checkpoints',4,'parent_checkpoint_id','text','YES',null::text),
        ('checkpoints',5,'type','text','YES',null::text),
        ('checkpoints',6,'checkpoint','jsonb','NO',null::text),
        ('checkpoints',7,'metadata','jsonb','NO','''{}''::jsonb'),
        ('checkpoint_blobs',1,'thread_id','text','NO',null::text),
        ('checkpoint_blobs',2,'checkpoint_ns','text','NO',chr(39)||chr(39)||'::text'),
        ('checkpoint_blobs',3,'channel','text','NO',null::text),
        ('checkpoint_blobs',4,'version','text','NO',null::text),
        ('checkpoint_blobs',5,'type','text','NO',null::text),
        ('checkpoint_blobs',6,'blob','bytea','YES',null::text),
        ('checkpoint_writes',1,'thread_id','text','NO',null::text),
        ('checkpoint_writes',2,'checkpoint_ns','text','NO',chr(39)||chr(39)||'::text'),
        ('checkpoint_writes',3,'checkpoint_id','text','NO',null::text),
        ('checkpoint_writes',4,'task_id','text','NO',null::text),
        ('checkpoint_writes',5,'idx','integer','NO',null::text),
        ('checkpoint_writes',6,'channel','text','NO',null::text),
        ('checkpoint_writes',7,'type','text','YES',null::text),
        ('checkpoint_writes',8,'blob','bytea','NO',null::text),
        ('checkpoint_writes',9,'task_path','text','NO',chr(39)||chr(39)||'::text')
    ), actual as (
        select table_name, ordinal_position::integer, column_name,
               data_type as column_type, is_nullable, column_default
          from information_schema.columns
         where table_schema='public'
           and table_name in ('checkpoint_migrations','checkpoints',
                              'checkpoint_blobs','checkpoint_writes')
    ), differences as (
        (select * from expected except select * from actual)
        union all
        (select * from actual except select * from expected)
    )
    select count(*) into v_mismatch_count from differences;
    if v_mismatch_count <> 0 then
        raise exception 'Checkpoint column definitions differ from 3.2.1 (% differences)',
            v_mismatch_count;
    end if;

    -- The package defines only these four primary keys; verify names, types,
    -- and exact ordered key columns, rejecting extra or altered constraints.
    with expected(table_name, constraint_name, constraint_type, definition) as (values
        ('checkpoint_migrations','checkpoint_migrations_pkey','p','PRIMARY KEY (v)'),
        ('checkpoints','checkpoints_pkey','p','PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)'),
        ('checkpoint_blobs','checkpoint_blobs_pkey','p','PRIMARY KEY (thread_id, checkpoint_ns, channel, version)'),
        ('checkpoint_writes','checkpoint_writes_pkey','p','PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)')
    ), actual as (
        select t.relname as table_name, c.conname as constraint_name,
               c.contype::text as constraint_type,
               pg_catalog.pg_get_constraintdef(c.oid) as definition
          from pg_catalog.pg_constraint c
          join pg_catalog.pg_class t on t.oid=c.conrelid
         where c.connamespace='public'::regnamespace
           and t.relname in ('checkpoint_migrations','checkpoints',
                             'checkpoint_blobs','checkpoint_writes')
    ), differences as (
        (select * from expected except select * from actual)
        union all
        (select * from actual except select * from expected)
    )
    select count(*) into v_mismatch_count from differences;
    if v_mismatch_count <> 0 then
        raise exception 'Checkpoint constraints/primary keys differ from 3.2.1 (% differences)',
            v_mismatch_count;
    end if;

    -- Compare every index definition, including primary-key indexes, unique
    -- flags and ordered key columns. Normalize whitespace only.
    with expected(table_name, index_name, definition) as (values
        ('checkpoint_migrations','checkpoint_migrations_pkey','CREATE UNIQUE INDEX checkpoint_migrations_pkey ON public.checkpoint_migrations USING btree (v)'),
        ('checkpoints','checkpoints_pkey','CREATE UNIQUE INDEX checkpoints_pkey ON public.checkpoints USING btree (thread_id, checkpoint_ns, checkpoint_id)'),
        ('checkpoints','checkpoints_thread_id_idx','CREATE INDEX checkpoints_thread_id_idx ON public.checkpoints USING btree (thread_id)'),
        ('checkpoint_blobs','checkpoint_blobs_pkey','CREATE UNIQUE INDEX checkpoint_blobs_pkey ON public.checkpoint_blobs USING btree (thread_id, checkpoint_ns, channel, version)'),
        ('checkpoint_blobs','checkpoint_blobs_thread_id_idx','CREATE INDEX checkpoint_blobs_thread_id_idx ON public.checkpoint_blobs USING btree (thread_id)'),
        ('checkpoint_writes','checkpoint_writes_pkey','CREATE UNIQUE INDEX checkpoint_writes_pkey ON public.checkpoint_writes USING btree (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)'),
        ('checkpoint_writes','checkpoint_writes_thread_id_idx','CREATE INDEX checkpoint_writes_thread_id_idx ON public.checkpoint_writes USING btree (thread_id)')
    ), actual as (
        select tablename as table_name, indexname as index_name,
               regexp_replace(indexdef, '\s+', ' ', 'g') as definition
          from pg_catalog.pg_indexes
         where schemaname='public'
           and tablename in ('checkpoint_migrations','checkpoints',
                             'checkpoint_blobs','checkpoint_writes')
    ), differences as (
        (select table_name, index_name,
                regexp_replace(definition, '\s+', ' ', 'g') as definition from expected
         except select * from actual)
        union all
        (select * from actual
         except select table_name, index_name,
                regexp_replace(definition, '\s+', ' ', 'g') from expected)
    )
    select count(*) into v_mismatch_count from differences;
    if v_mismatch_count <> 0 then
        raise exception 'Checkpoint index definitions differ from 3.2.1 (% differences)',
            v_mismatch_count;
    end if;

    -- Ownership is not specified by the upstream package DDL; preserve the
    -- exact owner observed in preflight (postgres) and reject drift.
    if exists (
        select 1 from pg_catalog.pg_class c
        where c.relnamespace='public'::regnamespace
          and c.relname in ('checkpoint_migrations','checkpoints',
                            'checkpoint_blobs','checkpoint_writes')
          and pg_catalog.pg_get_userbyid(c.relowner) <> 'postgres'
    ) or (
        select count(*) from pg_catalog.pg_class c
        where c.relnamespace='public'::regnamespace
          and c.relname in ('checkpoint_migrations','checkpoints',
                            'checkpoint_blobs','checkpoint_writes')
          and c.relkind='r'
    ) <> 4 then
        raise exception 'Checkpoint table owner or relation kind differs from preflight';
    end if;

end;
$preflight$;

create schema if not exists inventory_checkpoints;

-- Preserve Homework 4's public objects and create independent tables for this
-- assignment, matching the already-verified 3.2.1 source schema.
create table inventory_checkpoints.checkpoint_migrations (
    v integer not null,
    constraint checkpoint_migrations_pkey primary key (v)
);

create table inventory_checkpoints.checkpoints (
    thread_id text not null,
    checkpoint_ns text not null default '',
    checkpoint_id text not null,
    parent_checkpoint_id text,
    type text,
    checkpoint jsonb not null,
    metadata jsonb not null default '{}'::jsonb,
    constraint checkpoints_pkey primary key (thread_id, checkpoint_ns, checkpoint_id)
);

create table inventory_checkpoints.checkpoint_blobs (
    thread_id text not null,
    checkpoint_ns text not null default '',
    channel text not null,
    version text not null,
    type text not null,
    blob bytea,
    constraint checkpoint_blobs_pkey primary key (thread_id, checkpoint_ns, channel, version)
);

create table inventory_checkpoints.checkpoint_writes (
    thread_id text not null,
    checkpoint_ns text not null default '',
    checkpoint_id text not null,
    task_id text not null,
    idx integer not null,
    channel text not null,
    type text,
    blob bytea not null,
    task_path text not null default '',
    constraint checkpoint_writes_pkey primary key (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);

create index checkpoints_thread_id_idx
    on inventory_checkpoints.checkpoints using btree (thread_id);
create index checkpoint_blobs_thread_id_idx
    on inventory_checkpoints.checkpoint_blobs using btree (thread_id);
create index checkpoint_writes_thread_id_idx
    on inventory_checkpoints.checkpoint_writes using btree (thread_id);

-- Check that the newly created objects match the verified public 3.2.1
-- structures and indexes before recording any package migration version.
do $target_schema_check$
declare
    v_mismatch_count integer;
begin
    with source_columns as (
        select table_name, ordinal_position, column_name, data_type,
               is_nullable, column_default
          from information_schema.columns
         where table_schema='public'
           and table_name in ('checkpoint_migrations','checkpoints',
                              'checkpoint_blobs','checkpoint_writes')
    ), target_columns as (
        select table_name, ordinal_position, column_name, data_type,
               is_nullable, column_default
          from information_schema.columns
         where table_schema='inventory_checkpoints'
           and table_name in ('checkpoint_migrations','checkpoints',
                              'checkpoint_blobs','checkpoint_writes')
    ), differences as (
        (select * from source_columns except select * from target_columns)
        union all
        (select * from target_columns except select * from source_columns)
    )
    select count(*) into v_mismatch_count from differences;
    if v_mismatch_count <> 0 then
        raise exception 'New checkpoint columns differ from verified 3.2.1 source';
    end if;

    with source_constraints as (
        select t.relname as table_name, c.conname, c.contype::text as constraint_type,
               pg_catalog.pg_get_constraintdef(c.oid) as definition
          from pg_catalog.pg_constraint c
          join pg_catalog.pg_class t on t.oid=c.conrelid
         where c.connamespace='public'::regnamespace
           and t.relname in ('checkpoint_migrations','checkpoints',
                             'checkpoint_blobs','checkpoint_writes')
    ), target_constraints as (
        select t.relname as table_name, c.conname, c.contype::text as constraint_type,
               pg_catalog.pg_get_constraintdef(c.oid) as definition
          from pg_catalog.pg_constraint c
          join pg_catalog.pg_class t on t.oid=c.conrelid
         where c.connamespace='inventory_checkpoints'::regnamespace
           and t.relname in ('checkpoint_migrations','checkpoints',
                             'checkpoint_blobs','checkpoint_writes')
    ), differences as (
        (select * from source_constraints except select * from target_constraints)
        union all
        (select * from target_constraints except select * from source_constraints)
    )
    select count(*) into v_mismatch_count from differences;
    if v_mismatch_count <> 0 then
        raise exception 'New checkpoint constraints differ from verified 3.2.1 source';
    end if;

    with source_indexes as (
        select tablename, indexname,
               regexp_replace(indexdef, '\s+', ' ', 'g') as definition
          from pg_catalog.pg_indexes
         where schemaname='public'
           and tablename in ('checkpoint_migrations','checkpoints',
                             'checkpoint_blobs','checkpoint_writes')
    ), target_indexes as (
        select tablename, indexname,
               regexp_replace(
                   replace(indexdef, 'inventory_checkpoints.', 'public.'),
                   '\s+', ' ', 'g'
               ) as definition
          from pg_catalog.pg_indexes
         where schemaname='inventory_checkpoints'
           and tablename in ('checkpoint_migrations','checkpoints',
                             'checkpoint_blobs','checkpoint_writes')
    ), differences as (
        (select * from source_indexes except select * from target_indexes)
        union all
        (select * from target_indexes except select * from source_indexes)
    )
    select count(*) into v_mismatch_count from differences;
    if v_mismatch_count <> 0 then
        raise exception 'New checkpoint indexes differ from verified 3.2.1 source';
    end if;
end;
$target_schema_check$;

-- Only after the new target schema matches the verified source, record the
-- package migration state for the LangGraph runtime.
insert into inventory_checkpoints.checkpoint_migrations (v)
select version_number
from generate_series(0, 9) as versions(version_number);

-- Remove the pre-existing broad privileges, including the non-DML grants.
-- anon/authenticated and PUBLIC receive no checkpoint table privileges.
revoke all privileges on table
    inventory_checkpoints.checkpoint_migrations,
    inventory_checkpoints.checkpoints,
    inventory_checkpoints.checkpoint_blobs,
    inventory_checkpoints.checkpoint_writes
from public, anon, authenticated, service_role;

revoke all on schema inventory_checkpoints from public, anon, authenticated;
grant usage on schema inventory_checkpoints to service_role;

-- Runtime setup() is not called. The API role can inspect recorded versions,
-- while the checkpoint saver operations use the three data tables.
grant select on table inventory_checkpoints.checkpoint_migrations to service_role;

grant select, insert, update, delete on table
    inventory_checkpoints.checkpoints,
    inventory_checkpoints.checkpoint_blobs,
    inventory_checkpoints.checkpoint_writes
to service_role;

alter table inventory_checkpoints.checkpoint_migrations enable row level security;
alter table inventory_checkpoints.checkpoints enable row level security;
alter table inventory_checkpoints.checkpoint_blobs enable row level security;
alter table inventory_checkpoints.checkpoint_writes enable row level security;

-- Post-create assertions: the Homework 4 public tables and contents match the
-- locked snapshot; the independent target has versions 0..9,
-- RLS is on, and only service_role has the intended target-table privileges.
do $postflight$
declare
    v_migrations integer;
    v_checkpoints integer;
    v_blobs integer;
    v_writes integer;
    v_versions integer[];
    v_table text;
    v_privilege text;
    v_expected boolean;
    v_actual boolean;
begin
    select count(*) into v_migrations from inventory_checkpoints.checkpoint_migrations;
    select count(*) into v_checkpoints from inventory_checkpoints.checkpoints;
    select count(*) into v_blobs from inventory_checkpoints.checkpoint_blobs;
    select count(*) into v_writes from inventory_checkpoints.checkpoint_writes;
    select array_agg(v order by v) into v_versions
      from inventory_checkpoints.checkpoint_migrations;
    if (v_checkpoints, v_blobs, v_writes)
       is distinct from (0, 0, 0) or v_migrations <> 10 then
        raise exception 'Target checkpoint row-count mismatch: %, %, %, %',
            v_migrations, v_checkpoints, v_blobs, v_writes;
    end if;
    if v_versions is distinct from array[0,1,2,3,4,5,6,7,8,9]::integer[] then
        raise exception 'Created checkpoint package versions differ: %', v_versions;
    end if;

    if to_regclass('public.checkpoint_migrations') is null
       or to_regclass('public.checkpoints') is null
       or to_regclass('public.checkpoint_blobs') is null
       or to_regclass('public.checkpoint_writes') is null
       or (select count(*) from public.checkpoint_migrations) is distinct from
          (select row_count from pg_temp.stage1_checkpoint_public_snapshot where table_name='checkpoint_migrations')
       or (select count(*) from public.checkpoints) is distinct from
          (select row_count from pg_temp.stage1_checkpoint_public_snapshot where table_name='checkpoints')
       or (select count(*) from public.checkpoint_blobs) is distinct from
          (select row_count from pg_temp.stage1_checkpoint_public_snapshot where table_name='checkpoint_blobs')
       or (select count(*) from public.checkpoint_writes) is distinct from
          (select row_count from pg_temp.stage1_checkpoint_public_snapshot where table_name='checkpoint_writes')
       or (select array_agg(v order by v) from public.checkpoint_migrations) is distinct from
          (select versions from pg_temp.stage1_checkpoint_public_snapshot where table_name='checkpoint_migrations') then
        raise exception 'Homework 4 public checkpoint tables or contents changed';
    end if;

    -- The preflight and target-schema comparison checked full definitions;
    -- confirm the same seven primary-key/thread indexes exist in the target.
    if (select count(*) from pg_catalog.pg_indexes
        where schemaname='inventory_checkpoints'
          and indexname in (
              'checkpoint_migrations_pkey',
              'checkpoints_pkey', 'checkpoints_thread_id_idx',
              'checkpoint_blobs_pkey', 'checkpoint_blobs_thread_id_idx',
              'checkpoint_writes_pkey', 'checkpoint_writes_thread_id_idx'
          )) <> 7 then
        raise exception 'Checkpoint index set differs from 3.2.1 in inventory_checkpoints';
    end if;

    if not has_schema_privilege('service_role','inventory_checkpoints','USAGE') then
        raise exception 'service_role lacks checkpoint schema USAGE';
    end if;

    -- Verify exact checkpoint table privileges for the trusted API role and
    -- confirm anon/authenticated have no table privileges.
    foreach v_table in array array[
        'inventory_checkpoints.checkpoint_migrations',
        'inventory_checkpoints.checkpoints',
        'inventory_checkpoints.checkpoint_blobs',
        'inventory_checkpoints.checkpoint_writes'
    ] loop
        foreach v_privilege in array array[
            'SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER','MAINTAIN'
        ] loop
            v_expected := v_privilege='SELECT'
                or (v_table <> 'inventory_checkpoints.checkpoint_migrations'
                    and v_privilege in ('INSERT','UPDATE','DELETE'));
            v_actual := has_table_privilege('service_role',v_table,v_privilege);
            if v_actual is distinct from v_expected then
                raise exception 'service_role % on % is %, expected %',
                    v_privilege,v_table,v_actual,v_expected;
            end if;
            if has_table_privilege('anon',v_table,v_privilege)
               or has_table_privilege('authenticated',v_table,v_privilege) then
                raise exception 'anon/authenticated unexpectedly has % on %',
                    v_privilege,v_table;
            end if;
        end loop;
    end loop;

    foreach v_table in array array[
        'inventory_checkpoints.checkpoint_migrations',
        'inventory_checkpoints.checkpoints',
        'inventory_checkpoints.checkpoint_blobs',
        'inventory_checkpoints.checkpoint_writes'
    ] loop
        if not (select c.relrowsecurity from pg_catalog.pg_class c
                where c.oid=to_regclass(v_table)) then
            raise exception 'RLS is not enabled on %', v_table;
        end if;
        if has_table_privilege('anon', v_table, 'SELECT')
           or has_table_privilege('anon', v_table, 'INSERT')
           or has_table_privilege('anon', v_table, 'UPDATE')
           or has_table_privilege('anon', v_table, 'DELETE')
           or has_table_privilege('anon', v_table, 'TRUNCATE')
           or has_table_privilege('anon', v_table, 'REFERENCES')
           or has_table_privilege('anon', v_table, 'TRIGGER')
           or has_table_privilege('anon', v_table, 'MAINTAIN')
           or has_table_privilege('authenticated', v_table, 'SELECT')
           or has_table_privilege('authenticated', v_table, 'INSERT')
           or has_table_privilege('authenticated', v_table, 'UPDATE')
           or has_table_privilege('authenticated', v_table, 'DELETE')
           or has_table_privilege('authenticated', v_table, 'TRUNCATE')
           or has_table_privilege('authenticated', v_table, 'REFERENCES')
           or has_table_privilege('authenticated', v_table, 'TRIGGER')
           or has_table_privilege('authenticated', v_table, 'MAINTAIN')
           or has_table_privilege('service_role', v_table, 'TRUNCATE')
           or has_table_privilege('service_role', v_table, 'REFERENCES')
           or has_table_privilege('service_role', v_table, 'TRIGGER')
           or has_table_privilege('service_role', v_table, 'MAINTAIN') then
            raise exception 'Unexpected elevated table privilege remains on %', v_table;
        end if;
    end loop;
end;
$postflight$;

commit;
