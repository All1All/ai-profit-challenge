-- 0021: marketing posts proposed by agents (owner 2026-12-17: each agent plans and runs its own marketing;
-- the owner only supplies what it asks for). An agent drafts a post for a channel it chose; the owner gets it
-- in Telegram and either publishes it himself on his account ("published") or rejects it. Agents never hold
-- social credentials and never post directly.

create table public.marketing_posts (
  id              uuid primary key default gen_random_uuid(),
  challenge_id    uuid not null references public.challenges(id),
  agent_id        uuid not null,
  workspace_id    uuid not null,
  product_id      uuid references public.agent_products(id),
  channel         text not null check (length(channel) between 2 and 60),      -- chosen by the agent, e.g. 'X', 'Pinterest'
  target          text check (target is null or length(target) <= 200),       -- e.g. the store account, a named community
  content         text not null check (length(content) between 10 and 3000),
  link_url        text check (link_url is null or link_url ~ '^https://'),
  goal            text not null check (length(goal) between 10 and 500),
  status          text not null default 'pending'
                    check (status in ('pending', 'published', 'rejected', 'expired')),
  notified_at     timestamptz,
  owner_message   text,                                                        -- telegram chat:message ref
  decided_by      uuid references public.principals(id),
  decided_at      timestamptz,
  created_at      timestamptz not null default now(),
  foreign key (agent_id, workspace_id) references public.agents(id, workspace_id)
);
create index marketing_posts_agent_idx on public.marketing_posts(agent_id, created_at desc);

alter table public.marketing_posts enable row level security;
create policy marketing_posts_select on public.marketing_posts for select to apc_app
  using (public.can_read_agent_row(agent_id));
create policy marketing_posts_insert on public.marketing_posts for insert to apc_app
  with check (public.is_system());
create policy marketing_posts_update on public.marketing_posts for update to apc_app
  using (public.is_system() or public.has_role('owner')) with check (public.is_system() or public.has_role('owner'));
grant select, insert, update on public.marketing_posts to apc_app;

-- Owner decision. Only the owner, only once, only from pending.
create function public.decide_marketing_post(p_id uuid, p_decision text, p_ref text default null)
returns void language plpgsql set search_path = public as $$
begin
  if not public.has_role('owner') then
    raise exception 'only the owner can decide marketing posts' using errcode = '42501';
  end if;
  if p_decision not in ('published', 'rejected') then
    raise exception 'unknown decision %', p_decision;
  end if;
  update public.marketing_posts
     set status = p_decision, decided_by = public.current_principal_id(), decided_at = now(),
         owner_message = coalesce(p_ref, owner_message)
   where id = p_id and status = 'pending';
  if not found then
    raise exception 'post is not pending' using errcode = 'P0002';
  end if;
end;
$$;

insert into public.agent_permissions(agent_id, workspace_id, permission_code, resource_type, max_risk_level)
select a.id, a.workspace_id, t.code, 'tool', 2
  from public.agents a
  cross join (values ('tool:propose_marketing_post'), ('tool:list_my_marketing_posts')) as t(code)
 where a.kind = 'competitor'
   and not exists (select 1 from public.agent_permissions p
                    where p.agent_id = a.id and p.permission_code = t.code and p.revoked_at is null);

do $$
declare r text;
begin
  foreach r in array array['anon', 'authenticated'] loop
    if exists (select 1 from pg_roles where rolname = r) then
      execute format('revoke all on public.marketing_posts from %I', r);
      execute format('revoke execute on function public.decide_marketing_post(uuid, text, text) from %I', r);
    end if;
  end loop;
end $$;
revoke execute on function public.decide_marketing_post(uuid, text, text) from public;
grant execute on function public.decide_marketing_post(uuid, text, text) to apc_app;
