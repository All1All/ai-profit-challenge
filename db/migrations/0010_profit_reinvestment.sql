-- 0010_profit_reinvestment.sql
-- Owner decision D-019 (2026-12-13): an agent may reinvest up to 50% of its verified net profit
-- into its own budget without approval. Anything above that needs an owner-approved
-- 'revenue_reinvestment' request (handled by decide_approval as a budget increase).

alter table public.budget_transactions drop constraint budget_transactions_tx_type_check;
alter table public.budget_transactions add constraint budget_transactions_tx_type_check
  check (tx_type in ('allocation','increase','expense','vendor_refund','adjustment','model_usage','reinvestment'));
alter table public.budget_transactions drop constraint budget_tx_sign_chk;
alter table public.budget_transactions add constraint budget_tx_sign_chk check (
     (tx_type in ('allocation','increase','vendor_refund','reinvestment') and amount_usd > 0)
  or (tx_type = 'expense' and amount_usd < 0 and expense_id is not null)
  or (tx_type = 'model_usage' and amount_usd < 0 and model_usage_day is not null)
  or (tx_type = 'adjustment'));

-- Reinvestment headroom = 50% of verified net profit (profit ledger) minus what was already reinvested.
create or replace function public.reinvestment_headroom(p_agent uuid)
returns numeric language plpgsql stable security definer set search_path = public
as $$
declare net numeric; done numeric;
begin
  perform public.assert(public.can_read_agent_row(p_agent), 'not allowed');
  select coalesce(sum(amount_usd), 0) into net from public.profit_ledger where agent_id = p_agent;
  select coalesce(sum(amount_usd), 0) into done from public.budget_transactions
   where agent_id = p_agent and tx_type = 'reinvestment';
  return greatest(round(0.5 * net - done, 2), 0);
end;
$$;

create or replace function public.reinvest_profit(p_agent uuid, p_amount numeric, p_reason text)
returns numeric language plpgsql security definer set search_path = public
as $$
declare b public.budgets; c public.challenges; room numeric;
begin
  perform public.assert(public.is_acting_agent_or_system(p_agent), 'not allowed to reinvest for this agent');
  perform public.assert(p_amount > 0, 'amount must be positive', 'check_violation');
  perform public.assert(coalesce(length(trim(p_reason)), 0) > 0, 'reason required', 'check_violation');
  select * into b from public.budgets where agent_id = p_agent for update;
  perform public.assert(found, 'agent has no budget', 'no_data_found');
  select * into c from public.challenges where id = b.challenge_id;
  perform public.assert(c.status in ('active','sustainability'), 'challenge is not running', 'check_violation');
  room := public.reinvestment_headroom(p_agent);
  perform public.assert(p_amount <= room,
    format('reinvestment above 50%% of verified net profit needs owner approval (available %s, requested %s)', room, p_amount),
    'check_violation');
  insert into public.budget_transactions(budget_id, agent_id, tx_type, amount_usd, description, recorded_by)
  values (b.id, p_agent, 'reinvestment', p_amount, 'Profit reinvestment: ' || p_reason, public.current_principal_id());
  perform public.log_event('profit_reinvested', p_agent, jsonb_build_object('amount_usd', p_amount, 'reason', p_reason));
  return room - p_amount;
end;
$$;
