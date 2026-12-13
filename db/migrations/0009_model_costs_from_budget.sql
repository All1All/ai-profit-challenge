-- 0009_model_costs_from_budget.sql
-- Owner decision D-016 (2026-12-13): model costs are paid from each competitor's own USD 100 budget.
-- Model usage is debited from the budget daily (one 'model_usage' transaction per UTC day), and
-- spend not yet posted is already subtracted from the available balance, so it is never overstated.

alter table public.budget_transactions add column model_usage_day date;

alter table public.budget_transactions drop constraint budget_transactions_tx_type_check;
alter table public.budget_transactions add constraint budget_transactions_tx_type_check
  check (tx_type in ('allocation','increase','expense','vendor_refund','adjustment','model_usage'));
alter table public.budget_transactions drop constraint budget_tx_sign_chk;
alter table public.budget_transactions add constraint budget_tx_sign_chk check (
     (tx_type in ('allocation','increase','vendor_refund') and amount_usd > 0)
  or (tx_type = 'expense' and amount_usd < 0 and expense_id is not null)
  or (tx_type = 'model_usage' and amount_usd < 0 and model_usage_day is not null)
  or (tx_type = 'adjustment'));
alter table public.budget_transactions add constraint budget_tx_model_day_chk
  check ((tx_type = 'model_usage') = (model_usage_day is not null));
create unique index budget_tx_model_usage_day_uniq on public.budget_transactions(agent_id, model_usage_day)
  where model_usage_day is not null;

-- Model spend has already happened when it is posted, so it may take a balance below zero (the
-- router then blocks further calls). Every other debit still must not overdraw the budget.
create or replace function public.tg_budget_non_negative()
returns trigger language plpgsql
as $$
declare bal numeric;
begin
  if new.amount_usd >= 0 or new.tx_type = 'model_usage' then
    return null;
  end if;
  select coalesce(sum(amount_usd),0) into bal from public.budget_transactions where budget_id = new.budget_id;
  if bal < 0 then
    raise exception 'budget % would become negative (%)', new.budget_id, bal using errcode = 'check_violation';
  end if;
  return null;
end;
$$;

-- Model usage of a competitor not yet posted to its budget (days without a model_usage transaction).
create or replace function public.unposted_model_spend(p_agent uuid)
returns numeric language sql stable security definer set search_path = public
as $$
  select coalesce(sum(u.cost_usd), 0) from public.model_usage u
  where u.agent_id = p_agent
    and not exists (select 1 from public.budget_transactions t
                    where t.agent_id = p_agent and t.model_usage_day = (u.created_at at time zone 'UTC')::date);
$$;
revoke execute on function public.unposted_model_spend(uuid) from public;

create or replace function public.budget_available(p_budget uuid)
returns numeric language plpgsql stable security definer set search_path = public
as $$
declare v_agent uuid;
begin
  select agent_id into v_agent from public.budgets where id = p_budget;
  perform public.assert(v_agent is not null and public.can_read_agent_row(v_agent), 'not allowed to read this budget');
  return round(coalesce((select sum(amount_usd) from public.budget_transactions where budget_id = p_budget), 0)
       - coalesce((select sum(amount_usd) from public.budget_reservations
                   where budget_id = p_budget and status = 'active' and expires_at > now()), 0)
       - public.unposted_model_spend(v_agent), 2);
end;
$$;

-- Daily job: post one UTC day of model spend to the budget and to the profit ledger (idempotent).
create or replace function public.post_model_usage_to_ledger(p_agent uuid, p_day date)
returns numeric language plpgsql security definer set search_path = public
as $$
declare total numeric; v_src uuid; a public.agents; b public.budgets;
begin
  perform public.assert(public.is_system(), 'system only');
  select * into a from public.agents where id = p_agent;
  perform public.assert(a.kind = 'competitor', 'only competitor usage is posted per agent', 'check_violation');
  perform public.assert(p_day < (now() at time zone 'UTC')::date, 'only completed UTC days can be posted', 'check_violation');
  select round(coalesce(sum(cost_usd),0), 2) into total from public.model_usage
   where agent_id = p_agent and (created_at at time zone 'UTC')::date = p_day;
  v_src := md5('model_usage:' || p_agent::text || ':' || p_day::text)::uuid;
  if total > 0 and not exists (select 1 from public.profit_ledger where source_table = 'model_usage_daily' and source_id = v_src) then
    insert into public.profit_ledger(challenge_id, agent_id, entry_type, amount_usd, source_table, source_id, occurred_at, recorded_by)
    values (a.challenge_id, p_agent, 'model_usage', -total, 'model_usage_daily', v_src,
            ((p_day + 1)::timestamp at time zone 'UTC') - interval '1 second', public.current_principal_id());
  end if;
  if total > 0 then
    select * into b from public.budgets where agent_id = p_agent;
    insert into public.budget_transactions(budget_id, agent_id, tx_type, amount_usd, model_usage_day, description, recorded_by)
    values (b.id, p_agent, 'model_usage', -total, p_day, 'Model usage ' || p_day::text, public.current_principal_id())
    on conflict (agent_id, model_usage_day) where model_usage_day is not null do nothing;
  end if;
  return total;
end;
$$;
