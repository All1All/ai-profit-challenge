-- 0004_finance.sql
-- Budgets, immutable budget ledger, reservations, customers, sales, refunds, expenses,
-- infrastructure cost allocation, model usage and the verified profit ledger.
--
-- Golden rules (docs/07-financial-rules.md):
--   * Net Profit = Collected Revenue - All Attributable Costs.
--   * Only VERIFIED, COLLECTED revenue from EXTERNAL customers reaches profit_ledger.
--   * Ledgers are append-only; corrections are new compensating entries.
--   * Budget balance can never go below zero; agents cannot borrow or transfer.

create table public.budgets (
  id                  uuid primary key default gen_random_uuid(),
  challenge_id        uuid not null references public.challenges(id),
  agent_id            uuid not null,
  workspace_id        uuid not null,
  currency            char(3) not null default 'USD' check (currency = 'USD'),
  approved_limit_usd  numeric(14,2) not null check (approved_limit_usd >= 0),
  -- Per-agent daily LLM spend cap enforced by the model router (see docs/03-model-selection.md)
  daily_model_cap_usd numeric(14,2) not null default 1.50 check (daily_model_cap_usd >= 0),
  status              text not null default 'open' check (status in ('open','frozen','closed')),
  created_at          timestamptz not null default now(),
  updated_at          timestamptz not null default now(),
  foreign key (agent_id, workspace_id) references public.agents(id, workspace_id),
  foreign key (agent_id, challenge_id) references public.agents(id, challenge_id),
  unique (challenge_id, agent_id),
  unique (id, agent_id)
);
create trigger budgets_updated_at before update on public.budgets for each row execute function public.tg_set_updated_at();

create table public.budget_reservations (
  id              uuid primary key default gen_random_uuid(),
  budget_id       uuid not null,
  agent_id        uuid not null,
  amount_usd      numeric(14,2) not null check (amount_usd > 0),
  purpose         text not null,
  status          text not null default 'active' check (status in ('active','consumed','released','expired')),
  expires_at      timestamptz not null default (now() + interval '24 hours'),
  created_by      uuid references public.principals(id),
  created_at      timestamptz not null default now(),
  updated_at      timestamptz not null default now(),
  foreign key (budget_id, agent_id) references public.budgets(id, agent_id)
);
create index budget_reservations_active_idx on public.budget_reservations(budget_id) where status = 'active';
create trigger budget_reservations_updated_at before update on public.budget_reservations for each row execute function public.tg_set_updated_at();

create table public.customers (
  id                  uuid primary key default gen_random_uuid(),
  agent_id            uuid not null,
  workspace_id        uuid not null,
  display_name        text not null,
  segment             text not null default 'b2c' check (segment in ('b2b','b2c')),
  country             char(2),
  contact_email_hash  text,                -- sha256 of normalised email; raw PII lives only in the agent's CRM tool
  acquisition_channel text,
  is_internal         boolean not null default false,   -- owner, staff, other agents => never counts as a sale
  consent             jsonb not null default '{}'::jsonb,
  created_at          timestamptz not null default now(),
  updated_at          timestamptz not null default now(),
  foreign key (agent_id, workspace_id) references public.agents(id, workspace_id),
  unique (id, agent_id)
);
create index customers_email_hash_idx on public.customers(contact_email_hash);
create trigger customers_updated_at before update on public.customers for each row execute function public.tg_set_updated_at();

create table public.sales (
  id                     uuid primary key default gen_random_uuid(),
  agent_id               uuid not null,
  workspace_id           uuid not null,
  project_id             uuid,
  customer_id            uuid,
  description            text not null,
  currency               char(3) not null,
  amount_original        numeric(14,2) not null check (amount_original > 0),
  fx_rate_to_usd         numeric(14,6) not null check (fx_rate_to_usd > 0),
  gross_amount_usd       numeric(14,2) not null check (gross_amount_usd > 0),
  fee_amount_usd         numeric(14,2) not null default 0 check (fee_amount_usd >= 0),
  status                 text not null default 'pending'
                         check (status in ('pending','collected','partially_refunded','refunded','disputed','cancelled','failed')),
  payment_provider       text,
  provider_payment_id    text,
  is_recurring           boolean not null default false,
  recurring_interval     text check (recurring_interval in ('month','year')),
  verification_status    text not null default 'unverified' check (verification_status in ('unverified','verified','rejected')),
  verification_evidence  jsonb,
  verified_by            uuid references public.principals(id),
  verified_at            timestamptz,
  collected_at           timestamptz,
  created_by             uuid references public.principals(id) default public.current_principal_id(),
  created_at             timestamptz not null default now(),
  updated_at             timestamptz not null default now(),
  foreign key (agent_id, workspace_id) references public.agents(id, workspace_id),
  foreign key (project_id, agent_id) references public.projects(id, agent_id),
  foreign key (customer_id, agent_id) references public.customers(id, agent_id),
  unique (payment_provider, provider_payment_id),
  constraint sales_recurring_chk check (is_recurring = (recurring_interval is not null)),
  constraint sales_fee_chk check (fee_amount_usd <= gross_amount_usd),
  constraint sales_verified_chk check (
    verification_status <> 'verified'
    or (verified_by is not null and verified_at is not null and provider_payment_id is not null
        and customer_id is not null and collected_at is not null and verification_evidence is not null))
);
create index sales_agent_idx on public.sales(agent_id, status, verification_status);
create trigger sales_updated_at before update on public.sales for each row execute function public.tg_set_updated_at();

-- Agents may record a claimed sale, but only the financial controller / payment webhook can
-- change its verification or collection fields.
create or replace function public.tg_guard_sales()
returns trigger language plpgsql security definer set search_path = public
as $$
declare
  privileged boolean := public.is_system()
                        or public.has_role('financial_controller', public.agent_challenge_id(new.agent_id));
begin
  if privileged then return new; end if;
  if tg_op = 'INSERT' then
    if new.verification_status <> 'unverified' or new.verified_by is not null or new.status not in ('pending') then
      raise exception 'agents may only record pending, unverified sales' using errcode = 'insufficient_privilege';
    end if;
  else
    if new.verification_status is distinct from old.verification_status
       or new.verified_by is distinct from old.verified_by
       or new.status is distinct from old.status
       or new.gross_amount_usd is distinct from old.gross_amount_usd
       or new.fee_amount_usd is distinct from old.fee_amount_usd
       or new.collected_at is distinct from old.collected_at
       or new.provider_payment_id is distinct from old.provider_payment_id
       or new.agent_id is distinct from old.agent_id then
      raise exception 'financial fields of a sale can only be changed by the financial controller'
        using errcode = 'insufficient_privilege';
    end if;
  end if;
  return new;
end;
$$;
create trigger sales_guard before insert or update on public.sales for each row execute function public.tg_guard_sales();

create table public.refunds (
  id                  uuid primary key default gen_random_uuid(),
  sale_id             uuid not null references public.sales(id),
  agent_id            uuid not null references public.agents(id),
  amount_usd          numeric(14,2) not null check (amount_usd > 0),
  reason              text,
  provider_refund_id  text,
  refunded_at         timestamptz not null default now(),
  recorded_by         uuid references public.principals(id),
  created_at          timestamptz not null default now(),
  unique (sale_id, provider_refund_id)
);
create trigger refunds_immutable before update or delete on public.refunds for each row execute function public.tg_block_mutation();

create table public.expenses (
  id                    uuid primary key default gen_random_uuid(),
  agent_id              uuid not null,
  workspace_id          uuid not null,
  project_id            uuid,
  experiment_id         uuid,
  category              text not null check (category in
                          ('operating','acquisition','infrastructure','model_usage','tooling','learning','payment_fees','other')),
  vendor                text not null,
  description           text not null,
  currency              char(3) not null default 'USD',
  amount_original       numeric(14,2) not null check (amount_original > 0),
  amount_usd            numeric(14,2) not null check (amount_usd > 0),
  reservation_id        uuid references public.budget_reservations(id),
  paid_from_budget      boolean not null default true,
  receipt_ref           text,
  verification_status   text not null default 'unverified' check (verification_status in ('unverified','verified','rejected')),
  incurred_at           timestamptz not null default now(),
  recorded_by           uuid references public.principals(id),
  created_at            timestamptz not null default now(),
  foreign key (agent_id, workspace_id) references public.agents(id, workspace_id),
  foreign key (project_id, agent_id) references public.projects(id, agent_id),
  foreign key (experiment_id, agent_id) references public.experiments(id, agent_id),
  unique (reservation_id)
);
create index expenses_agent_idx on public.expenses(agent_id, incurred_at desc);

create table public.budget_transactions (
  id                   uuid primary key default gen_random_uuid(),
  budget_id            uuid not null,
  agent_id             uuid not null,
  tx_type              text not null check (tx_type in ('allocation','increase','expense','vendor_refund','adjustment')),
  amount_usd           numeric(14,2) not null check (amount_usd <> 0),
  approval_request_id  uuid references public.approval_requests(id),
  expense_id           uuid references public.expenses(id),
  description          text not null,
  recorded_by          uuid references public.principals(id),
  created_at           timestamptz not null default now(),
  foreign key (budget_id, agent_id) references public.budgets(id, agent_id),
  constraint budget_tx_sign_chk check (
       (tx_type in ('allocation','increase','vendor_refund') and amount_usd > 0)
    or (tx_type = 'expense' and amount_usd < 0 and expense_id is not null)
    or (tx_type = 'adjustment')),
  constraint budget_tx_increase_approval_chk check (tx_type <> 'increase' or approval_request_id is not null)
);
create index budget_transactions_budget_idx on public.budget_transactions(budget_id, created_at);
create trigger budget_transactions_immutable before update or delete on public.budget_transactions
  for each row execute function public.tg_block_mutation();

-- Hard invariant: the ledger balance of a budget never goes negative.
create or replace function public.tg_budget_non_negative()
returns trigger language plpgsql
as $$
declare bal numeric;
begin
  select coalesce(sum(amount_usd),0) into bal from public.budget_transactions where budget_id = new.budget_id;
  if bal < 0 then
    raise exception 'budget % would become negative (%)', new.budget_id, bal using errcode = 'check_violation';
  end if;
  return null;
end;
$$;
create constraint trigger budget_transactions_non_negative after insert on public.budget_transactions
  deferrable initially immediate for each row execute function public.tg_budget_non_negative();

create table public.infrastructure_costs (
  id             uuid primary key default gen_random_uuid(),
  challenge_id   uuid not null references public.challenges(id),
  vendor         text not null,
  description    text not null,
  period_start   date not null,
  period_end     date not null,
  amount_usd     numeric(14,2) not null check (amount_usd > 0),
  receipt_ref    text,
  recorded_by    uuid references public.principals(id),
  created_at     timestamptz not null default now(),
  constraint infra_period_chk check (period_end >= period_start)
);

create table public.infrastructure_cost_allocations (
  id                     uuid primary key default gen_random_uuid(),
  infrastructure_cost_id uuid not null references public.infrastructure_costs(id),
  agent_id               uuid not null references public.agents(id),
  amount_usd             numeric(14,2) not null check (amount_usd >= 0),
  method                 text not null check (method in ('equal','usage','manual')),
  created_at             timestamptz not null default now(),
  unique (infrastructure_cost_id, agent_id)
);

create table public.model_usage (
  id                  uuid primary key default gen_random_uuid(),
  agent_id            uuid not null references public.agents(id),
  task_id             uuid references public.tasks(id),
  route               text not null,             -- logical route, e.g. 'strategy', 'worker', 'extract'
  provider            text not null,
  model_id            text not null,
  input_tokens        integer not null default 0 check (input_tokens >= 0),
  output_tokens       integer not null default 0 check (output_tokens >= 0),
  cache_read_tokens   integer not null default 0 check (cache_read_tokens >= 0),
  cache_write_tokens  integer not null default 0 check (cache_write_tokens >= 0),
  cost_usd            numeric(12,6) not null default 0 check (cost_usd >= 0),
  latency_ms          integer check (latency_ms >= 0),
  outcome             text not null check (outcome in ('success','error','fallback','refusal','budget_blocked')),
  error_code          text,
  created_at          timestamptz not null default now()
);
create index model_usage_agent_day_idx on public.model_usage(agent_id, created_at);

-- Verified profit ledger: the only source for profit, scoring and rankings.
create table public.profit_ledger (
  id            uuid primary key default gen_random_uuid(),
  challenge_id  uuid not null references public.challenges(id),
  agent_id      uuid not null,
  entry_type    text not null check (entry_type in (
                  'revenue','refund','payment_fee','operating_expense','acquisition_cost',
                  'infrastructure_allocation','model_usage','tooling','learning','other_cost')),
  amount_usd    numeric(14,2) not null,
  is_recurring  boolean not null default false,
  source_table  text not null,
  source_id     uuid not null,
  occurred_at   timestamptz not null,
  recorded_by   uuid references public.principals(id),
  created_at    timestamptz not null default now(),
  foreign key (agent_id, challenge_id) references public.agents(id, challenge_id),
  unique (source_table, source_id, entry_type),
  constraint profit_ledger_sign_chk check (
       (entry_type = 'revenue' and amount_usd > 0)
    or (entry_type <> 'revenue' and amount_usd <= 0))
);
create index profit_ledger_agent_idx on public.profit_ledger(agent_id, occurred_at);
create trigger profit_ledger_immutable before update or delete on public.profit_ledger
  for each row execute function public.tg_block_mutation();
