-- 0007_business_functions.sql
-- The only paths that move money or change approval state. Every function checks the caller.
-- Conservative accounting: costs hit the profit ledger when incurred; revenue only when
-- collected AND verified (docs/07-financial-rules.md).

create or replace function public.assert(p_cond boolean, p_msg text, p_code text default 'insufficient_privilege')
returns void language plpgsql immutable
as $$ begin if not coalesce(p_cond, false) then raise exception '%', p_msg using errcode = p_code; end if; end; $$;

create or replace function public.is_acting_agent_or_system(p_agent uuid)
returns boolean language sql stable security definer set search_path = public
as $$ select p_agent = public.current_active_agent_id() or public.is_system(); $$;

-- ----------------------------------------------------------- budget balance
create or replace function public.budget_available(p_budget uuid)
returns numeric language plpgsql stable security definer set search_path = public
as $$
declare v_agent uuid;
begin
  select agent_id into v_agent from public.budgets where id = p_budget;
  perform public.assert(v_agent is not null and public.can_read_agent_row(v_agent), 'not allowed to read this budget');
  return coalesce((select sum(amount_usd) from public.budget_transactions where budget_id = p_budget), 0)
       - coalesce((select sum(amount_usd) from public.budget_reservations
                   where budget_id = p_budget and status = 'active' and expires_at > now()), 0);
end;
$$;

create or replace function public.reserve_budget(p_agent uuid, p_amount numeric, p_purpose text, p_ttl interval default interval '24 hours')
returns uuid language plpgsql security definer set search_path = public
as $$
declare b public.budgets; c public.challenges; v_id uuid;
begin
  perform public.assert(public.is_acting_agent_or_system(p_agent), 'not allowed to reserve budget for this agent');
  perform public.assert(p_amount > 0, 'amount must be positive', 'check_violation');
  select * into b from public.budgets where agent_id = p_agent for update;
  perform public.assert(found, 'agent has no budget', 'no_data_found');
  select * into c from public.challenges where id = b.challenge_id;
  perform public.assert(c.status in ('active','sustainability'), 'challenge is not running', 'check_violation');
  perform public.assert(b.status = 'open', 'budget is not open', 'check_violation');
  update public.budget_reservations set status = 'expired'
   where budget_id = b.id and status = 'active' and expires_at <= now();
  perform public.assert(public.budget_available(b.id) >= p_amount,
         format('insufficient budget: available %s, requested %s', public.budget_available(b.id), p_amount), 'check_violation');
  insert into public.budget_reservations(budget_id, agent_id, amount_usd, purpose, expires_at, created_by)
  values (b.id, p_agent, p_amount, p_purpose, now() + p_ttl, public.current_principal_id())
  returning id into v_id;
  return v_id;
end;
$$;

create or replace function public.release_reservation(p_reservation uuid)
returns void language plpgsql security definer set search_path = public
as $$
declare r public.budget_reservations;
begin
  select * into r from public.budget_reservations where id = p_reservation for update;
  perform public.assert(found, 'reservation not found', 'no_data_found');
  perform public.assert(public.is_acting_agent_or_system(r.agent_id), 'not allowed');
  perform public.assert(r.status = 'active', 'reservation is not active', 'check_violation');
  update public.budget_reservations set status = 'released' where id = r.id;
end;
$$;

-- Turn a reservation into a real expense (after the payment tool actually paid the vendor).
create or replace function public.consume_reservation(
  p_reservation uuid, p_amount_usd numeric, p_category text, p_vendor text, p_description text,
  p_currency char(3) default 'USD', p_amount_original numeric default null, p_receipt_ref text default null,
  p_project uuid default null, p_experiment uuid default null)
returns uuid language plpgsql security definer set search_path = public
as $$
declare r public.budget_reservations; b public.budgets; v_expense uuid; v_entry text;
begin
  select * into r from public.budget_reservations where id = p_reservation for update;
  perform public.assert(found, 'reservation not found', 'no_data_found');
  perform public.assert(public.is_acting_agent_or_system(r.agent_id), 'not allowed');
  perform public.assert(r.status = 'active' and r.expires_at > now(), 'reservation is not active', 'check_violation');
  perform public.assert(p_amount_usd > 0, 'amount must be positive', 'check_violation');
  select * into b from public.budgets where id = r.budget_id for update;
  -- Over-run beyond the reservation must fit in the remaining free balance.
  if p_amount_usd > r.amount_usd then
    perform public.assert(public.budget_available(b.id) >= p_amount_usd - r.amount_usd,
                          'expense exceeds reservation and available budget', 'check_violation');
  end if;

  insert into public.expenses(agent_id, workspace_id, project_id, experiment_id, category, vendor, description,
                              currency, amount_original, amount_usd, reservation_id, paid_from_budget, receipt_ref, recorded_by)
  values (r.agent_id, b.workspace_id, p_project, p_experiment, p_category, p_vendor, p_description,
          p_currency, coalesce(p_amount_original, p_amount_usd), p_amount_usd, r.id, true, p_receipt_ref, public.current_principal_id())
  returning id into v_expense;

  update public.budget_reservations set status = 'consumed' where id = r.id;

  insert into public.budget_transactions(budget_id, agent_id, tx_type, amount_usd, expense_id, description, recorded_by)
  values (b.id, r.agent_id, 'expense', -p_amount_usd, v_expense, p_description, public.current_principal_id());

  v_entry := case p_category
               when 'acquisition' then 'acquisition_cost' when 'infrastructure' then 'infrastructure_allocation'
               when 'model_usage' then 'model_usage' when 'tooling' then 'tooling' when 'learning' then 'learning'
               when 'payment_fees' then 'payment_fee' when 'operating' then 'operating_expense' else 'other_cost' end;
  insert into public.profit_ledger(challenge_id, agent_id, entry_type, amount_usd, source_table, source_id, occurred_at, recorded_by)
  values (b.challenge_id, r.agent_id, v_entry, -p_amount_usd, 'expenses', v_expense, now(), public.current_principal_id());
  return v_expense;
end;
$$;

-- ----------------------------------------------------------- approvals
create or replace function public.decide_approval(
  p_request uuid, p_decision text, p_channel text, p_note text default null, p_channel_ref text default null)
returns void language plpgsql security definer set search_path = public
as $$
declare r public.approval_requests; b public.budgets; v_resource text;
begin
  select * into r from public.approval_requests where id = p_request for update;
  perform public.assert(found, 'approval request not found', 'no_data_found');
  -- Owner-only. Competition Manager can never approve, including for itself.
  perform public.assert(public.is_owner(r.challenge_id), 'only the challenge owner can decide approvals');
  perform public.assert(p_decision in ('approved','rejected','needs_info'), 'invalid decision', 'check_violation');
  perform public.assert(p_channel in ('dashboard','telegram'), 'invalid channel', 'check_violation');
  perform public.assert(r.status in ('pending','needs_info'), 'request already closed: ' || r.status, 'check_violation');
  if r.expires_at <= now() then
    update public.approval_requests set status = 'expired' where id = r.id;
    raise exception 'approval request expired' using errcode = 'check_violation';
  end if;

  insert into public.approval_decisions(approval_request_id, decision, decided_by, channel, channel_message_ref, note)
  values (r.id, p_decision, public.current_principal_id(), p_channel, p_channel_ref, p_note);

  update public.approval_requests
     set status = p_decision, decided_by = public.current_principal_id(), decided_at = now(),
         decision_channel = p_channel, decision_note = p_note
   where id = r.id;

  if p_decision = 'approved' then
    if r.request_type = 'budget_increase' then
      select * into b from public.budgets where agent_id = r.agent_id and challenge_id = r.challenge_id for update;
      insert into public.budget_transactions(budget_id, agent_id, tx_type, amount_usd, approval_request_id, description, recorded_by)
      values (b.id, r.agent_id, 'increase', r.expected_cost_usd, r.id, 'Approved budget increase: ' || r.requested_resource,
              public.current_principal_id());
      update public.budgets set approved_limit_usd = approved_limit_usd + r.expected_cost_usd where id = b.id;
    elsif r.requested_permission_code is not null then
      v_resource := case r.request_type when 'credential_access' then 'credential' when 'tool' then 'tool'
                        when 'paid_subscription' then 'integration' else 'action' end;
      insert into public.agent_permissions(agent_id, workspace_id, permission_code, resource_type, max_risk_level,
                                           scope, approval_request_id, granted_by, expires_at)
      values (r.agent_id, r.workspace_id, r.requested_permission_code, v_resource, r.risk_level,
              jsonb_build_object('max_cost_usd', r.expected_cost_usd), r.id, public.current_principal_id(),
              now() + coalesce(r.requested_duration, interval '7 days'));
    end if;
    update public.tasks set status = 'queued', blocked_reason = null
     where approval_request_id = r.id and status = 'waiting_approval';
  elsif p_decision = 'rejected' then
    update public.tasks set status = 'cancelled', blocked_reason = 'approval rejected'
     where approval_request_id = r.id and status = 'waiting_approval';
  end if;
end;
$$;

create or replace function public.expire_stale_items()
returns integer language plpgsql security definer set search_path = public
as $$
declare n integer := 0; k integer;
begin
  perform public.assert(public.is_system(), 'system only');
  update public.approval_requests set status = 'expired' where status in ('pending','needs_info') and expires_at <= now();
  get diagnostics k = row_count; n := n + k;
  update public.budget_reservations set status = 'expired' where status = 'active' and expires_at <= now();
  get diagnostics k = row_count; n := n + k;
  return n;
end;
$$;

-- ----------------------------------------------------------- revenue
-- Called by the payment-provider webhook handler (system) after signature verification.
create or replace function public.record_payment_collection(
  p_sale uuid, p_provider text, p_provider_payment_id text, p_gross_usd numeric, p_fee_usd numeric,
  p_collected_at timestamptz default now())
returns void language plpgsql security definer set search_path = public
as $$
declare s public.sales;
begin
  perform public.assert(public.is_system(), 'only the payment webhook may record collections');
  select * into s from public.sales where id = p_sale for update;
  perform public.assert(found, 'sale not found', 'no_data_found');
  perform public.assert(s.status = 'pending', 'sale is not pending', 'check_violation');
  update public.sales set status = 'collected', payment_provider = p_provider, provider_payment_id = p_provider_payment_id,
         gross_amount_usd = p_gross_usd, fee_amount_usd = p_fee_usd, collected_at = p_collected_at
   where id = s.id;
end;
$$;

create or replace function public.verify_sale(p_sale uuid, p_evidence jsonb)
returns void language plpgsql security definer set search_path = public
as $$
declare s public.sales; a public.agents; cu public.customers;
begin
  select * into s from public.sales where id = p_sale for update;
  perform public.assert(found, 'sale not found', 'no_data_found');
  select * into a from public.agents where id = s.agent_id;
  perform public.assert(public.is_system() or public.has_role('financial_controller', a.challenge_id),
                        'only the financial controller may verify sales');
  perform public.assert(a.kind = 'competitor', 'only competitor sales count', 'check_violation');
  perform public.assert(s.verification_status = 'unverified', 'sale already reviewed', 'check_violation');
  perform public.assert(s.status = 'collected' and s.collected_at is not null and s.provider_payment_id is not null,
                        'sale is not collected by a payment provider', 'check_violation');
  perform public.assert(s.customer_id is not null, 'sale has no customer', 'check_violation');
  select * into cu from public.customers where id = s.customer_id;
  perform public.assert(not cu.is_internal, 'internal transfers are not sales', 'check_violation');
  perform public.assert(p_evidence is not null and p_evidence <> '{}'::jsonb, 'evidence required', 'check_violation');

  update public.sales set verification_status = 'verified', verified_by = public.current_principal_id(),
         verified_at = now(), verification_evidence = p_evidence where id = s.id;

  insert into public.profit_ledger(challenge_id, agent_id, entry_type, amount_usd, is_recurring, source_table, source_id, occurred_at, recorded_by)
  values (a.challenge_id, s.agent_id, 'revenue', s.gross_amount_usd, s.is_recurring, 'sales', s.id, s.collected_at, public.current_principal_id());
  if s.fee_amount_usd > 0 then
    insert into public.profit_ledger(challenge_id, agent_id, entry_type, amount_usd, source_table, source_id, occurred_at, recorded_by)
    values (a.challenge_id, s.agent_id, 'payment_fee', -s.fee_amount_usd, 'sales', s.id, s.collected_at, public.current_principal_id());
  end if;
end;
$$;

create or replace function public.reject_sale(p_sale uuid, p_reason text)
returns void language plpgsql security definer set search_path = public
as $$
declare s public.sales;
begin
  select * into s from public.sales where id = p_sale for update;
  perform public.assert(found, 'sale not found', 'no_data_found');
  perform public.assert(public.is_system() or public.has_role('financial_controller', public.agent_challenge_id(s.agent_id)),
                        'only the financial controller may reject sales');
  perform public.assert(s.verification_status = 'unverified', 'sale already reviewed', 'check_violation');
  update public.sales set verification_status = 'rejected', verification_evidence = jsonb_build_object('rejection_reason', p_reason)
   where id = s.id;
end;
$$;

create or replace function public.record_refund(p_sale uuid, p_amount_usd numeric, p_reason text, p_provider_refund_id text)
returns uuid language plpgsql security definer set search_path = public
as $$
declare s public.sales; v_id uuid; v_refunded numeric;
begin
  select * into s from public.sales where id = p_sale for update;
  perform public.assert(found, 'sale not found', 'no_data_found');
  perform public.assert(public.is_system() or public.has_role('financial_controller', public.agent_challenge_id(s.agent_id)),
                        'only the financial controller or webhook may record refunds');
  perform public.assert(s.status in ('collected','partially_refunded','disputed'), 'sale cannot be refunded', 'check_violation');
  select coalesce(sum(amount_usd),0) into v_refunded from public.refunds where sale_id = s.id;
  perform public.assert(v_refunded + p_amount_usd <= s.gross_amount_usd, 'refund exceeds sale amount', 'check_violation');
  insert into public.refunds(sale_id, agent_id, amount_usd, reason, provider_refund_id, recorded_by)
  values (s.id, s.agent_id, p_amount_usd, p_reason, p_provider_refund_id, public.current_principal_id())
  returning id into v_id;
  update public.sales set status = case when v_refunded + p_amount_usd = s.gross_amount_usd then 'refunded' else 'partially_refunded' end
   where id = s.id;
  if s.verification_status = 'verified' then
    insert into public.profit_ledger(challenge_id, agent_id, entry_type, amount_usd, source_table, source_id, occurred_at, recorded_by)
    values (public.agent_challenge_id(s.agent_id), s.agent_id, 'refund', -p_amount_usd, 'refunds', v_id, now(), public.current_principal_id());
  end if;
  return v_id;
end;
$$;

-- ----------------------------------------------------------- shared costs
create or replace function public.allocate_infrastructure_cost(p_cost uuid)
returns void language plpgsql security definer set search_path = public
as $$
declare ic public.infrastructure_costs; n integer; share numeric; remainder numeric; i integer := 0; ag record; amt numeric; v_alloc uuid;
begin
  select * into ic from public.infrastructure_costs where id = p_cost for update;
  perform public.assert(found, 'cost not found', 'no_data_found');
  perform public.assert(public.is_system() or public.is_owner(ic.challenge_id)
                        or public.has_role('financial_controller', ic.challenge_id), 'not allowed');
  perform public.assert(not exists (select 1 from public.infrastructure_cost_allocations where infrastructure_cost_id = ic.id),
                        'cost already allocated', 'check_violation');
  select count(*) into n from public.agents where challenge_id = ic.challenge_id and kind = 'competitor';
  perform public.assert(n > 0, 'no competitors', 'check_violation');
  share := round(ic.amount_usd / n, 2);
  remainder := ic.amount_usd - share * n;
  for ag in select id from public.agents where challenge_id = ic.challenge_id and kind = 'competitor' order by code loop
    i := i + 1;
    amt := share + case when i = n then remainder else 0 end;   -- last agent absorbs rounding cents
    insert into public.infrastructure_cost_allocations(infrastructure_cost_id, agent_id, amount_usd, method)
    values (ic.id, ag.id, amt, 'equal') returning id into v_alloc;
    if amt > 0 then
      insert into public.profit_ledger(challenge_id, agent_id, entry_type, amount_usd, source_table, source_id, occurred_at, recorded_by)
      values (ic.challenge_id, ag.id, 'infrastructure_allocation', -amt, 'infrastructure_cost_allocations', v_alloc,
              ic.period_end::timestamptz, public.current_principal_id());
    end if;
  end loop;
end;
$$;

create or replace function public.model_spend_today(p_agent uuid)
returns numeric language plpgsql stable security definer set search_path = public
as $$
begin
  perform public.assert(public.can_read_agent_row(p_agent), 'not allowed');
  return coalesce((select sum(cost_usd) from public.model_usage
                   where agent_id = p_agent and created_at >= date_trunc('day', now())), 0);
end;
$$;

-- Daily job: post an agent's model spend for one UTC day to the profit ledger (idempotent).
create or replace function public.post_model_usage_to_ledger(p_agent uuid, p_day date)
returns numeric language plpgsql security definer set search_path = public
as $$
declare total numeric; v_src uuid; a public.agents;
begin
  perform public.assert(public.is_system(), 'system only');
  select * into a from public.agents where id = p_agent;
  perform public.assert(a.kind = 'competitor', 'only competitor usage is posted per agent', 'check_violation');
  select round(coalesce(sum(cost_usd),0), 2) into total from public.model_usage
   where agent_id = p_agent and created_at >= p_day::timestamptz and created_at < (p_day + 1)::timestamptz;
  v_src := md5('model_usage:' || p_agent::text || ':' || p_day::text)::uuid;
  if total > 0 and not exists (select 1 from public.profit_ledger where source_table = 'model_usage_daily' and source_id = v_src) then
    insert into public.profit_ledger(challenge_id, agent_id, entry_type, amount_usd, source_table, source_id, occurred_at, recorded_by)
    values (a.challenge_id, p_agent, 'model_usage', -total, 'model_usage_daily', v_src, (p_day + 1)::timestamptz - interval '1 second',
            public.current_principal_id());
  end if;
  return total;
end;
$$;

-- ----------------------------------------------------------- skills
create or replace function public.record_skill_test(p_acquisition uuid, p_passed boolean, p_score numeric, p_evidence jsonb)
returns void language plpgsql security definer set search_path = public
as $$
declare s public.skill_acquisitions;
begin
  select * into s from public.skill_acquisitions where id = p_acquisition for update;
  perform public.assert(found, 'not found', 'no_data_found');
  perform public.assert(public.is_system() or public.has_role('competition_manager', public.agent_challenge_id(s.agent_id)),
                        'only the capability evaluator may record skill tests');
  perform public.assert(p_evidence is not null, 'evidence required', 'check_violation');
  update public.skill_acquisitions
     set test_attempts = test_attempts + 1, test_passed = p_passed, test_score = p_score, test_evidence = p_evidence,
         status = case when p_passed then 'verified' else 'failed' end,
         verified_by = case when p_passed then public.current_principal_id() end,
         verified_at = case when p_passed then now() end,
         proficiency = case when p_passed then p_score end
   where id = s.id;
end;
$$;

-- ----------------------------------------------------------- reporting view
-- security_invoker => the caller's RLS applies: agents see only their own row.
create or replace view public.agent_financial_summary with (security_invoker = true) as
select
  a.id   as agent_id,
  a.code as agent_code,
  a.challenge_id,
  coalesce((select sum(s.gross_amount_usd) from public.sales s
            where s.agent_id = a.id and s.verification_status = 'verified'), 0)                         as gross_revenue_usd,
  coalesce(sum(pl.amount_usd) filter (where pl.entry_type = 'revenue'), 0)                                as collected_revenue_usd,
  -coalesce(sum(pl.amount_usd) filter (where pl.entry_type = 'refund'), 0)                                as refunds_usd,
  -coalesce(sum(pl.amount_usd) filter (where pl.entry_type in ('operating_expense','payment_fee','tooling','learning','other_cost')), 0) as operating_expenses_usd,
  -coalesce(sum(pl.amount_usd) filter (where pl.entry_type = 'acquisition_cost'), 0)                      as acquisition_costs_usd,
  -coalesce(sum(pl.amount_usd) filter (where pl.entry_type = 'infrastructure_allocation'), 0)             as infrastructure_allocation_usd,
  -coalesce(sum(pl.amount_usd) filter (where pl.entry_type = 'model_usage'), 0)                           as model_usage_usd,
  coalesce(sum(pl.amount_usd), 0)                                                                         as net_profit_usd,
  coalesce(sum(pl.amount_usd) filter (where pl.entry_type = 'revenue' and pl.is_recurring), 0)            as recurring_revenue_usd,
  coalesce((select sum(case s.recurring_interval when 'year' then s.gross_amount_usd / 12 else s.gross_amount_usd end)
            from public.sales s
            where s.agent_id = a.id and s.is_recurring and s.verification_status = 'verified'
              and s.status = 'collected' and s.collected_at >= now() - interval '35 days'), 0)            as mrr_usd,
  coalesce((select public.budget_available(b.id) from public.budgets b where b.agent_id = a.id), 0)       as budget_available_usd,
  (select count(distinct s.customer_id) from public.sales s
    where s.agent_id = a.id and s.verification_status = 'verified')                                       as paying_customers
from public.agents a
left join public.profit_ledger pl on pl.agent_id = a.id
where a.kind = 'competitor' and public.can_read_agent_row(a.id)
group by a.id, a.code, a.challenge_id;

grant select on public.agent_financial_summary to apc_app;
grant execute on all functions in schema public to apc_app;
