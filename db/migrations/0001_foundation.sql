-- 0001_foundation.sql
-- Database roles, generic helpers and conventions.
-- Conventions:
--   * Single PostgreSQL database, single `public` schema (see docs/decision-log.md, D-011).
--   * All money is stored as numeric(14,2) in USD (`*_usd`) plus the original amount/currency when relevant.
--   * Every table has id (uuid), created_at, updated_at (where mutable).
--   * Application traffic runs as role `apc_app` and is subject to Row Level Security.
--     The migration owner bypasses RLS; only SECURITY DEFINER functions defined here
--     use that privilege, and each of them performs its own authorization checks.

do $$
begin
  if not exists (select 1 from pg_roles where rolname = 'apc_app') then
    create role apc_app nologin;
  end if;
end$$;

grant usage on schema public to apc_app;

-- Generic updated_at trigger
create or replace function public.tg_set_updated_at()
returns trigger
language plpgsql
as $$
begin
  new.updated_at := now();
  return new;
end;
$$;

-- Generic guard for append-only tables (ledgers, audit logs, decisions)
create or replace function public.tg_block_mutation()
returns trigger
language plpgsql
as $$
begin
  raise exception 'table % is append-only: % is not allowed', tg_table_name, tg_op
    using errcode = 'insufficient_privilege';
end;
$$;

-- Principal resolution.
-- Order: trusted platform setting `app.principal_id` (set by the API gateway / orchestrator
-- per transaction), then a Supabase-style JWT claim `principal_id`.
-- Agents NEVER receive database credentials; they reach the DB only through the
-- platform tool API, which sets this value from its own authenticated context.
create or replace function public.current_principal_id()
returns uuid
language plpgsql
stable
as $$
declare
  v text;
begin
  v := nullif(current_setting('app.principal_id', true), '');
  if v is null then
    begin
      v := nullif(current_setting('request.jwt.claims', true), '')::json ->> 'principal_id';
    exception when others then
      v := null;
    end;
  end if;
  return v::uuid;
end;
$$;
