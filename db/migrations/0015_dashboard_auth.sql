-- 0015_dashboard_auth.sql
-- Dashboard sign-in (Supabase Auth). The Control API verifies the user's access token
-- (JWKS signature, issuer, audience) and maps the auth user to a human principal here.
-- Only the platform system principal may resolve or link identities.

create or replace function public.principal_for_auth_user(p_auth_user uuid)
returns uuid language sql stable security definer set search_path = public
as $$ select id from public.principals where auth_user_id = p_auth_user and kind = 'human' and is_active
      and public.is_system(); $$;

-- Links a human principal to a Supabase Auth user once. Re-linking to a different user is refused.
create or replace function public.link_auth_user(p_principal uuid, p_auth_user uuid)
returns void language plpgsql security definer set search_path = public
as $$
declare p public.principals;
begin
  perform public.assert(public.is_system(), 'system only');
  select * into p from public.principals where id = p_principal for update;
  perform public.assert(found, 'principal not found', 'no_data_found');
  perform public.assert(p.kind = 'human', 'only people sign in to the dashboard', 'check_violation');
  perform public.assert(p.auth_user_id is null or p.auth_user_id = p_auth_user,
                        'principal is already linked to another sign-in', 'check_violation');
  update public.principals set auth_user_id = p_auth_user where id = p.id;
  perform public.log_event('auth_user_linked', null, jsonb_build_object('principal_id', p.id));
end;
$$;

do $$
begin
  if exists (select 1 from pg_roles where rolname = 'anon') then
    revoke execute on function public.principal_for_auth_user(uuid) from public;
    revoke execute on function public.link_auth_user(uuid, uuid) from public;
  end if;
end$$;
grant execute on function public.principal_for_auth_user(uuid) to apc_app;
grant execute on function public.link_auth_user(uuid, uuid) to apc_app;
