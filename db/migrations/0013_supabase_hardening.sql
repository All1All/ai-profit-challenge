-- 0013_supabase_hardening.sql
-- Supabase exposes the public schema through its Data API to the roles `anon`
-- and `authenticated`, and grants them privileges on new objects by default.
-- This platform reaches the database only through its own services (role
-- apc_app with app.principal_id set per transaction), so those API roles get
-- no access at all. The dashboard (Phase 6) will be served through the
-- Control API, not by direct Data API access.
-- On plain PostgreSQL (local, CI) these roles do not exist and this is a no-op.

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
    loop
      execute format('grant execute on function %s to apc_app', f.sig);
    end loop;
    execute 'revoke execute on all functions in schema public from public';
    execute 'alter default privileges in schema public revoke execute on functions from public';
    execute 'alter default privileges in schema public grant execute on functions to apc_app';
  end if;
end$$;
