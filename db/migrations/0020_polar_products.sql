-- 0020_polar_products.sql
-- Polar is the single sales and payment channel for all three agents (owner decision D-046,
-- 2026-12-16). The account is the owner's; the platform holds an organization access token
-- (never shown to agents) and receives signed webhooks.
--
--   agent_products  which Polar product belongs to which agent, so a paid order can be booked to
--                   the right agent. Only the platform (system) registers rows, after it created
--                   the product in Polar itself; agents read their own rows.
--   webhook_events  one row per delivered webhook id (Polar retries and may deliver twice), with
--                   the outcome. No payload or personal data is stored.

create table public.agent_products (
  id                   uuid primary key default gen_random_uuid(),
  agent_id             uuid not null,
  workspace_id         uuid not null,
  project_id           uuid,
  provider             text not null default 'polar' check (provider in ('polar')),
  environment          text not null check (environment in ('sandbox', 'production')),
  provider_product_id  text not null check (length(provider_product_id) between 1 and 100),
  checkout_url         text check (checkout_url ~ '^https://'),
  name                 text not null check (length(name) between 3 and 120),
  description          text not null check (length(description) between 20 and 4000),
  price_usd            numeric(10,2) not null check (price_usd >= 0.50 and price_usd <= 200),
  file_names           text[] not null default '{}',
  status               text not null default 'active' check (status in ('active', 'archived')),
  created_by           uuid references public.principals(id) default public.current_principal_id(),
  created_at           timestamptz not null default now(),
  updated_at           timestamptz not null default now(),
  foreign key (agent_id, workspace_id) references public.agents(id, workspace_id),
  foreign key (project_id, agent_id) references public.projects(id, agent_id),
  unique (provider, provider_product_id)
);
create index agent_products_agent_idx on public.agent_products(agent_id, status);
create trigger agent_products_updated_at before update on public.agent_products
  for each row execute function public.tg_set_updated_at();

-- A product may not compete with the owner's own service lines (D-041), same rule as opportunities.
create or replace function public.tg_product_no_owner_competition()
returns trigger language plpgsql security definer set search_path = public
as $$
begin
  if public.owner_service_conflict(public.agent_challenge_id(new.agent_id), new.name || ' ' || new.description) then
    raise exception 'this product competes with the owner''s own services; choose another product'
      using errcode = 'check_violation';
  end if;
  return new;
end;
$$;
create trigger agent_products_no_owner_competition before insert or update of name, description on public.agent_products
  for each row execute function public.tg_product_no_owner_competition();

alter table public.agent_products enable row level security;
create policy agent_products_select on public.agent_products for select to apc_app
  using (public.can_read_agent_row(agent_id));
create policy agent_products_insert on public.agent_products for insert to apc_app
  with check (public.is_system());
create policy agent_products_update on public.agent_products for update to apc_app
  using (public.is_system()) with check (public.is_system());
grant select, insert, update on public.agent_products to apc_app;

create table public.webhook_events (
  id            uuid primary key default gen_random_uuid(),
  provider      text not null check (provider in ('polar')),
  event_id      text not null check (length(event_id) between 1 and 200),
  event_type    text not null,
  object_id     text,                       -- e.g. the Polar order id
  outcome       text not null,              -- recorded | verified | collected_unverified | duplicate_sale | ignored | ...
  detail        jsonb not null default '{}'::jsonb,
  received_at   timestamptz not null default now(),
  unique (provider, event_id)
);
alter table public.webhook_events enable row level security;
create policy webhook_events_select on public.webhook_events for select to apc_app
  using (public.is_system() or public.has_role('owner') or public.has_role('financial_controller'));
create policy webhook_events_insert on public.webhook_events for insert to apc_app with check (public.is_system());
grant select, insert on public.webhook_events to apc_app;
create trigger webhook_events_immutable before update or delete on public.webhook_events
  for each row execute function public.tg_block_mutation();

-- Baseline permission for the two new agent tools, for agents seeded before this migration.
insert into public.agent_permissions(agent_id, workspace_id, permission_code, resource_type, max_risk_level)
select a.id, a.workspace_id, t.code, 'tool', 2
  from public.agents a
  cross join (values ('tool:publish_product'), ('tool:list_my_products')) as t(code)
 where a.kind = 'competitor'
   and not exists (select 1 from public.agent_permissions p
                    where p.agent_id = a.id and p.permission_code = t.code and p.revoked_at is null);

-- Keep the API roles out (Supabase), same as every migration since 0013.
do $$
declare r text;
begin
  foreach r in array array['anon', 'authenticated'] loop
    if exists (select 1 from pg_roles where rolname = r) then
      execute format('revoke all on public.agent_products from %I', r);
      execute format('revoke all on public.webhook_events from %I', r);
      execute format('revoke execute on function public.tg_product_no_owner_competition() from %I', r);
    end if;
  end loop;
end $$;
revoke execute on function public.tg_product_no_owner_competition() from public;
