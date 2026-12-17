-- 0019_principal_lookup.sql
-- The platform's services connect with a login role that is a member of apc_app (apc_service on
-- staging), not as the schema owner, so they cannot read `principals` before a principal is set
-- (RLS). These two lookups are what the services need to get started; they return ids only.

create or replace function public.system_principal_id()
returns uuid language sql stable security definer set search_path = public
as $$ select p.id from public.principals p
        join public.principal_roles r on r.principal_id = p.id
       where p.kind = 'service' and r.role_code = 'system' and r.revoked_at is null and p.is_active
       order by p.created_at limit 1; $$;

create or replace function public.agent_principal_id(p_agent uuid)
returns uuid language sql stable security definer set search_path = public
as $$ select id from public.principals where agent_id = p_agent and is_active limit 1; $$;

revoke execute on function public.system_principal_id() from public;
revoke execute on function public.agent_principal_id(uuid) from public;
grant execute on function public.system_principal_id() to apc_app;
grant execute on function public.agent_principal_id(uuid) to apc_app;
do $$
declare r text;
begin
  foreach r in array array['anon', 'authenticated'] loop
    if exists (select 1 from pg_roles where rolname = r) then
      execute format('revoke execute on function public.system_principal_id() from %I', r);
      execute format('revoke execute on function public.agent_principal_id(uuid) from %I', r);
    end if;
  end loop;
end $$;
