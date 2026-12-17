-- 0022: automatic policy (D-050, owner 2026-12-17). The owner asked to step back. With
-- challenges.settings.autonomy.auto_approve_free = true the system itself approves the free, low-risk
-- requests (tool / skill / permission, cost 0, risk <= 2). Each decision is recorded as made by the
-- system principal on channel 'policy' with the note 'automatic policy D-050', never in the owner's name.
-- Money (budget, subscriptions, commitments, ads), credentials and accounts, and contracts stay with the owner.
-- Marketing posts gain the states the automatic X publisher needs.

alter table public.approval_requests drop constraint if exists approval_requests_decision_channel_check;
alter table public.approval_requests add constraint approval_requests_decision_channel_check
  check (decision_channel in ('dashboard', 'telegram', 'policy'));
alter table public.approval_decisions drop constraint if exists approval_decisions_channel_check;
alter table public.approval_decisions add constraint approval_decisions_channel_check
  check (channel in ('dashboard', 'telegram', 'policy'));

create or replace function public.auto_decide_approvals(p_challenge uuid)
returns integer language plpgsql security definer set search_path = public
as $$
declare r public.approval_requests; v_sys uuid; n integer := 0; v_resource text;
begin
  perform public.assert(public.is_system(), 'system only');
  if coalesce((select settings #>> '{autonomy,auto_approve_free}' from public.challenges where id = p_challenge), 'false')
     <> 'true' then
    return 0;
  end if;
  v_sys := public.current_principal_id();
  for r in select * from public.approval_requests
            where challenge_id = p_challenge and status = 'pending' and expires_at > now()
              and request_type in ('tool', 'skill', 'permission')
              and expected_cost_usd = 0 and risk_level <= 2
            order by created_at
            for update skip locked loop
    insert into public.approval_decisions(approval_request_id, decision, decided_by, channel, note)
    values (r.id, 'approved', v_sys, 'policy', 'automatic policy D-050');
    update public.approval_requests
       set status = 'approved', decided_by = v_sys, decided_at = now(), decision_channel = 'policy',
           decision_note = 'automatic policy D-050'
     where id = r.id;
    if r.requested_permission_code is not null then
      v_resource := case r.request_type when 'tool' then 'tool' else 'action' end;
      insert into public.agent_permissions(agent_id, workspace_id, permission_code, resource_type, max_risk_level,
                                           scope, approval_request_id, granted_by, expires_at)
      values (r.agent_id, r.workspace_id, r.requested_permission_code, v_resource, r.risk_level,
              jsonb_build_object('max_cost_usd', 0), r.id, v_sys,
              now() + coalesce(r.requested_duration, interval '7 days'));
    end if;
    update public.tasks set status = 'queued', blocked_reason = null
     where approval_request_id = r.id and status = 'waiting_approval';
    n := n + 1;
  end loop;
  return n;
end;
$$;

-- Marketing posts: 'failed' when the automatic publisher could not post; where and at what cost it went out.
alter table public.marketing_posts drop constraint if exists marketing_posts_status_check;
alter table public.marketing_posts add constraint marketing_posts_status_check
  check (status in ('pending', 'published', 'rejected', 'expired', 'failed'));
alter table public.marketing_posts
  add column published_url text check (published_url is null or published_url ~ '^https://'),
  add column publish_cost_usd numeric(10,4) check (publish_cost_usd is null or publish_cost_usd >= 0),
  add column publish_error text check (publish_error is null or length(publish_error) <= 500);

do $$
declare r text;
begin
  foreach r in array array['anon', 'authenticated'] loop
    if exists (select 1 from pg_roles where rolname = r) then
      execute format('revoke execute on function public.auto_decide_approvals(uuid) from %I', r);
    end if;
  end loop;
end $$;
revoke execute on function public.auto_decide_approvals(uuid) from public;
grant execute on function public.auto_decide_approvals(uuid) to apc_app;

-- 'X' is one character: the 0021 minimum of 2 refused the channel name the tool itself suggests.
alter table public.marketing_posts drop constraint if exists marketing_posts_channel_check;
alter table public.marketing_posts add constraint marketing_posts_channel_check
  check (length(channel) between 1 and 60);

-- The store's X account (OAuth 2.0, PKCE). Tokens are encrypted by the platform before they are stored;
-- only the system principal can read or write these tables.
create table public.x_oauth_requests (
  state          text primary key check (length(state) between 20 and 200),
  challenge_id   uuid not null references public.challenges(id),
  code_verifier  text not null check (length(code_verifier) between 43 and 128),
  created_at     timestamptz not null default now(),
  used_at        timestamptz
);
create table public.x_accounts (
  challenge_id       uuid primary key references public.challenges(id),
  x_user_id          text,
  handle             text,
  access_token_enc   text not null,
  refresh_token_enc  text,
  expires_at         timestamptz not null,
  scopes             text,
  connected_at       timestamptz not null default now(),
  updated_at         timestamptz not null default now()
);
alter table public.x_oauth_requests enable row level security;
alter table public.x_accounts enable row level security;
create policy x_oauth_requests_system on public.x_oauth_requests for all to apc_app
  using (public.is_system()) with check (public.is_system());
create policy x_accounts_system on public.x_accounts for all to apc_app
  using (public.is_system()) with check (public.is_system());
grant select, insert, update on public.x_oauth_requests, public.x_accounts to apc_app;
do $$
declare r text;
begin
  foreach r in array array['anon', 'authenticated'] loop
    if exists (select 1 from pg_roles where rolname = r) then
      execute format('revoke all on public.x_oauth_requests, public.x_accounts from %I', r);
    end if;
  end loop;
end $$;
