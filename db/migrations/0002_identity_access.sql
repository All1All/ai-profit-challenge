-- 0002_identity_access.sql
-- Challenges, workspaces, agents, principals, RBAC roles and access helper functions.

create table public.challenges (
  id                            uuid primary key default gen_random_uuid(),
  name                          text not null,
  status                        text not null default 'draft'
                                check (status in ('draft','ready','active','sustainability','completed','cancelled')),
  duration_days                 integer not null default 30 check (duration_days between 1 and 365),
  sustainability_days           integer not null default 30 check (sustainability_days between 0 and 365),
  starts_at                     timestamptz,
  ends_at                       timestamptz,
  sustainability_ends_at        timestamptz,
  initial_budget_per_agent_usd  numeric(14,2) not null default 100.00 check (initial_budget_per_agent_usd >= 0),
  target_monthly_net_profit_usd numeric(14,2) not null default 500.00 check (target_monthly_net_profit_usd >= 0),
  target_markets                text[] not null default array['SA','GLOBAL'],
  -- Owner-controlled flags, e.g. {"model_costs_charged_to_budget": false, "revenue_reinvestment": "approval_required"}
  settings                      jsonb not null default '{}'::jsonb,
  created_at                    timestamptz not null default now(),
  updated_at                    timestamptz not null default now(),
  constraint challenges_dates_chk check (ends_at is null or starts_at is null or ends_at > starts_at),
  constraint challenges_active_needs_dates_chk check (status not in ('active','sustainability','completed') or (starts_at is not null and ends_at is not null))
);
create trigger challenges_updated_at before update on public.challenges for each row execute function public.tg_set_updated_at();

-- A workspace is the unit of isolation. One per competing agent, one control workspace
-- for the Competition Manager, one shared knowledge workspace per challenge.
create table public.workspaces (
  id            uuid primary key default gen_random_uuid(),
  challenge_id  uuid not null references public.challenges(id) on delete restrict,
  kind          text not null check (kind in ('agent','control','shared')),
  name          text not null,
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now(),
  unique (challenge_id, name)
);
create unique index workspaces_one_shared_per_challenge on public.workspaces(challenge_id) where kind = 'shared';
create unique index workspaces_one_control_per_challenge on public.workspaces(challenge_id) where kind = 'control';
create trigger workspaces_updated_at before update on public.workspaces for each row execute function public.tg_set_updated_at();

create table public.agents (
  id            uuid primary key default gen_random_uuid(),
  challenge_id  uuid not null references public.challenges(id) on delete restrict,
  workspace_id  uuid not null references public.workspaces(id) on delete restrict,
  code          text not null check (code ~ '^[A-Z][A-Z0-9_]{0,31}$'),
  name          text not null,
  kind          text not null check (kind in ('competitor','manager')),
  status        text not null default 'inactive' check (status in ('inactive','active','paused','suspended','retired')),
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now(),
  unique (challenge_id, code),
  unique (workspace_id),            -- one agent per workspace => strict isolation
  unique (id, workspace_id),        -- target for composite FKs that pin rows to the agent's workspace
  unique (id, challenge_id)
);
create index agents_challenge_idx on public.agents(challenge_id);
create trigger agents_updated_at before update on public.agents for each row execute function public.tg_set_updated_at();

create table public.agent_profiles (
  agent_id          uuid primary key references public.agents(id) on delete cascade,
  persona           text not null,
  primary_mission   text not null,
  initial_focus     text[] not null default '{}',
  current_strategy  text,
  current_objectives jsonb not null default '[]'::jsonb,
  constraints       jsonb not null default '{}'::jsonb,
  updated_at        timestamptz not null default now()
);
create trigger agent_profiles_updated_at before update on public.agent_profiles for each row execute function public.tg_set_updated_at();

-- Principals: humans, agents and platform services that act in the system.
create table public.principals (
  id                uuid primary key default gen_random_uuid(),
  kind              text not null check (kind in ('human','agent','service')),
  display_name      text not null,
  agent_id          uuid unique references public.agents(id) on delete restrict,
  auth_user_id      uuid unique,           -- Supabase auth.users.id for human dashboard users
  telegram_user_id  bigint unique,         -- owner-only approvals via Telegram
  is_active         boolean not null default true,
  created_at        timestamptz not null default now(),
  updated_at        timestamptz not null default now(),
  constraint principals_agent_link_chk check ((kind = 'agent') = (agent_id is not null))
);
create trigger principals_updated_at before update on public.principals for each row execute function public.tg_set_updated_at();

create table public.roles (
  code         text primary key check (code ~ '^[a-z_]+$'),
  description  text not null
);
insert into public.roles(code, description) values
  ('owner',                'Challenge owner: final approvals, budgets, launch'),
  ('competition_manager',  'Non-competing supervisor: monitoring, reports, rule enforcement'),
  ('financial_controller', 'Verifies revenue and expenses, reconciles payments'),
  ('agent',                'Competing autonomous business agent'),
  ('auditor',              'Read-only access to everything for review'),
  ('system',               'Platform services: orchestrator, payment webhooks, scoring job');

create table public.principal_roles (
  id            uuid primary key default gen_random_uuid(),
  principal_id  uuid not null references public.principals(id) on delete cascade,
  role_code     text not null references public.roles(code),
  challenge_id  uuid references public.challenges(id) on delete cascade,  -- null = global
  workspace_id  uuid references public.workspaces(id) on delete cascade,  -- optional narrowing (ABAC)
  granted_by    uuid references public.principals(id),
  valid_from    timestamptz not null default now(),
  expires_at    timestamptz,
  revoked_at    timestamptz,
  created_at    timestamptz not null default now(),
  constraint principal_roles_window_chk check (expires_at is null or expires_at > valid_from)
);
create unique index principal_roles_uniq on public.principal_roles(principal_id, role_code, coalesce(challenge_id, '00000000-0000-0000-0000-000000000000'::uuid), coalesce(workspace_id, '00000000-0000-0000-0000-000000000000'::uuid)) where revoked_at is null;
create index principal_roles_principal_idx on public.principal_roles(principal_id);

-- ---------------------------------------------------------------------------
-- Access helpers (SECURITY DEFINER so policies can consult role tables that
-- are themselves protected by RLS). All are STABLE and side-effect free.
-- ---------------------------------------------------------------------------

create or replace function public.current_agent_id()
returns uuid
language sql stable security definer set search_path = public
as $$
  select p.agent_id from public.principals p
  where p.id = public.current_principal_id() and p.is_active and p.kind = 'agent';
$$;

create or replace function public.has_role(p_role text, p_challenge uuid default null)
returns boolean
language sql stable security definer set search_path = public
as $$
  select exists (
    select 1
    from public.principal_roles r
    join public.principals p on p.id = r.principal_id and p.is_active
    where r.principal_id = public.current_principal_id()
      and r.role_code = p_role
      and r.revoked_at is null
      and r.valid_from <= now()
      and (r.expires_at is null or r.expires_at > now())
      and (r.challenge_id is null or p_challenge is null or r.challenge_id = p_challenge)
  );
$$;

create or replace function public.is_owner(p_challenge uuid default null)
returns boolean language sql stable security definer set search_path = public
as $$ select public.has_role('owner', p_challenge); $$;

create or replace function public.is_system()
returns boolean language sql stable security definer set search_path = public
as $$ select public.has_role('system', null); $$;

-- Staff readers can see every workspace of the challenge (non-competing roles).
create or replace function public.is_staff_reader(p_challenge uuid)
returns boolean language sql stable security definer set search_path = public
as $$
  select public.has_role('owner', p_challenge)
      or public.has_role('competition_manager', p_challenge)
      or public.has_role('financial_controller', p_challenge)
      or public.has_role('auditor', p_challenge)
      or public.has_role('system', p_challenge);
$$;

create or replace function public.agent_challenge_id(p_agent uuid)
returns uuid language sql stable security definer set search_path = public
as $$ select challenge_id from public.agents where id = p_agent; $$;

-- Row visibility for agent-owned records.
create or replace function public.can_read_agent_row(p_agent uuid)
returns boolean language sql stable security definer set search_path = public
as $$
  select p_agent = public.current_agent_id()
      or public.is_staff_reader(public.agent_challenge_id(p_agent));
$$;

create or replace function public.can_read_workspace(p_workspace uuid)
returns boolean language sql stable security definer set search_path = public
as $$
  select exists (
    select 1 from public.workspaces w
    where w.id = p_workspace
      and ( w.kind = 'shared'
            or exists (select 1 from public.agents a where a.workspace_id = w.id and a.id = public.current_agent_id())
            or public.is_staff_reader(w.challenge_id) )
  );
$$;
