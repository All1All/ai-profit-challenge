-- 0005_governance.sql
-- Evaluations (scoring), reports and the audit log with triggers on all business tables.

create table public.evaluations (
  id                        uuid primary key default gen_random_uuid(),
  challenge_id              uuid not null references public.challenges(id),
  agent_id                  uuid not null,
  period_type               text not null check (period_type in ('daily','weekly','provisional_final','sustainability_final')),
  period_start              timestamptz not null,
  period_end                timestamptz not null,
  version                   integer not null default 1 check (version >= 1),
  verified_net_profit_usd   numeric(14,2) not null,
  points_net_profit         numeric(5,2) not null check (points_net_profit between 0 and 40),
  points_sustainability     numeric(5,2) not null check (points_sustainability between 0 and 20),
  points_customers_sales    numeric(5,2) not null check (points_customers_sales between 0 and 15),
  points_capital_efficiency numeric(5,2) not null check (points_capital_efficiency between 0 and 10),
  points_delivery_quality   numeric(5,2) not null check (points_delivery_quality between 0 and 10),
  points_skills             numeric(5,2) not null check (points_skills between 0 and 5),
  total_points numeric(6,2) generated always as (
    points_net_profit + points_sustainability + points_customers_sales
    + points_capital_efficiency + points_delivery_quality + points_skills) stored,
  rank                      integer check (rank >= 1),
  inputs                    jsonb not null,           -- exact verified numbers used (reproducibility)
  scoring_version           text not null,
  computed_by               uuid references public.principals(id),
  created_at                timestamptz not null default now(),
  foreign key (agent_id, challenge_id) references public.agents(id, challenge_id),
  unique (agent_id, period_type, period_end, version),
  constraint evaluations_period_chk check (period_end > period_start)
);
create trigger evaluations_immutable before update or delete on public.evaluations
  for each row execute function public.tg_block_mutation();

create table public.reports (
  id                     uuid primary key default gen_random_uuid(),
  challenge_id           uuid not null references public.challenges(id),
  agent_id               uuid references public.agents(id),   -- null = competition-wide
  report_type            text not null check (report_type in ('daily','weekly','provisional_final','sustainability_final','incident','agent_self')),
  period_start           timestamptz not null,
  period_end             timestamptz not null,
  title                  text not null,
  content_md             text not null,
  data                   jsonb not null default '{}'::jsonb,
  author_principal_id    uuid references public.principals(id) default public.current_principal_id(),
  delivered_telegram_at  timestamptz,
  created_at             timestamptz not null default now(),
  constraint reports_period_chk check (period_end >= period_start)
);
create index reports_challenge_idx on public.reports(challenge_id, report_type, period_end desc);

create table public.audit_logs (
  id               bigint generated always as identity primary key,
  occurred_at      timestamptz not null default now(),
  actor_principal  uuid,
  db_role          text not null default current_user,
  action           text not null check (action in ('INSERT','UPDATE','DELETE','EVENT')),
  table_name       text not null,
  row_id           text,
  agent_id         uuid,
  old_data         jsonb,
  new_data         jsonb,
  txid             bigint not null default txid_current()
);
create index audit_logs_table_row_idx on public.audit_logs(table_name, row_id);
create index audit_logs_agent_idx on public.audit_logs(agent_id, occurred_at desc);
create trigger audit_logs_immutable before update or delete on public.audit_logs
  for each row execute function public.tg_block_mutation();

create or replace function public.tg_audit()
returns trigger language plpgsql security definer set search_path = public
as $$
declare
  rec jsonb := case when tg_op = 'DELETE' then to_jsonb(old) else to_jsonb(new) end;
begin
  insert into public.audit_logs(actor_principal, action, table_name, row_id, agent_id, old_data, new_data)
  values (public.current_principal_id(), tg_op, tg_table_name, rec ->> 'id',
          nullif(rec ->> 'agent_id','')::uuid,
          case when tg_op in ('UPDATE','DELETE') then to_jsonb(old) end,
          case when tg_op in ('INSERT','UPDATE') then to_jsonb(new) end);
  return null;
end;
$$;

-- Application-level events (e.g. tool executed, permission denied) go through this function.
create or replace function public.log_event(p_event text, p_agent uuid, p_data jsonb)
returns void language plpgsql security definer set search_path = public
as $$
begin
  insert into public.audit_logs(actor_principal, action, table_name, row_id, agent_id, new_data)
  values (public.current_principal_id(), 'EVENT', 'event:' || p_event, null, p_agent, p_data);
end;
$$;

do $$
declare t text;
begin
  foreach t in array array[
    'challenges','workspaces','agents','agent_profiles','principals','principal_roles','agent_permissions',
    'approval_requests','approval_decisions','opportunities','market_research','projects','tasks','experiments',
    'skills','skill_acquisitions','tools','tool_requests','agent_memory','shared_knowledge',
    'budgets','budget_reservations','budget_transactions','customers','sales','refunds','expenses',
    'infrastructure_costs','infrastructure_cost_allocations','profit_ledger','evaluations','reports']
  loop
    execute format('create trigger %I after insert or update or delete on public.%I for each row execute function public.tg_audit()',
                   t || '_audit', t);
  end loop;
end$$;
