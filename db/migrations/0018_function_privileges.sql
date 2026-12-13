-- 0018_function_privileges.sql
-- Re-applies the 0013 function hardening for the role that now runs migrations on Supabase.
-- 0013 ran through the Supabase connector; later migrations run as `postgres` through the pooler,
-- and default privileges are per creating role, so functions from 0017 were again executable by
-- anon/authenticated (Supabase advisor, 2026-12-13). Idempotent; a no-op without those roles,
-- except that owner_service_conflict() is closed to everyone but its trigger on every install,
-- so agents cannot probe the owner's service list through it.

revoke execute on function public.owner_service_conflict(uuid, text) from public;
revoke execute on function public.owner_service_conflict(uuid, text) from apc_app;

do $$
declare
  r text;
  f record;
begin
  foreach r in array array['anon', 'authenticated'] loop
    if exists (select 1 from pg_roles where rolname = r) then
      execute format('revoke all on all tables in schema public from %I', r);
      execute format('revoke all on all sequences in schema public from %I', r);
      execute format('revoke all on all functions in schema public from %I', r);
      execute format('alter default privileges in schema public revoke all on tables from %I', r);
      execute format('alter default privileges in schema public revoke all on sequences from %I', r);
      execute format('alter default privileges in schema public revoke all on functions from %I', r);
    end if;
  end loop;
  -- Functions are executable by PUBLIC by default. Keep exactly the access
  -- apc_app has today, then remove PUBLIC so the API roles cannot call them.
  if exists (select 1 from pg_roles where rolname = 'anon') then
    for f in
      select p.oid::regprocedure::text as sig
      from pg_proc p join pg_namespace n on n.oid = p.pronamespace
      where n.nspname = 'public'
        and has_function_privilege('apc_app', p.oid, 'execute')
        and p.proname <> 'owner_service_conflict'
    loop
      execute format('grant execute on function %s to apc_app', f.sig);
    end loop;
    execute 'revoke execute on all functions in schema public from public';
    execute 'alter default privileges in schema public revoke execute on functions from public';
    execute 'alter default privileges in schema public grant execute on functions to apc_app';
  end if;
end$$;
