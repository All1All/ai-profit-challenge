-- 0012_approvals_scoring_reports.sql
-- Phase 5: Telegram approval tracking, delivery feedback for the quality score, evaluations
-- written by the scoring engine, and approved revenue reinvestment above the 50% cap funds the budget.

-- ---------------------------------------------------------------- telegram delivery of approval requests
alter table public.approval_requests
  add column telegram_chat_id bigint,
  add column telegram_message_id bigint,
  add column notified_at timestamptz;

create or replace function public.mark_approval_notified(p_request uuid, p_chat bigint, p_message bigint)
returns void language plpgsql security definer set search_path = public
as $$
begin
  perform public.assert(public.is_system(), 'system only');
  update public.approval_requests set telegram_chat_id = p_chat, telegram_message_id = p_message, notified_at = now()
   where id = p_request;
end;
$$;

-- ---------------------------------------------------------------- decisions
-- Same as 0007, plus: an approved revenue_reinvestment request funds the budget like a budget increase.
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
    if r.request_type in ('budget_increase','revenue_reinvestment') then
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

-- ---------------------------------------------------------------- delivery feedback (platform survey only)
create table public.delivery_feedback (
  id            uuid primary key default gen_random_uuid(),
  agent_id      uuid not null references public.agents(id),
  sale_id       uuid not null references public.sales(id),
  rating        smallint not null check (rating between 1 and 5),
  comment       text,
  source        text not null default 'platform_survey' check (source = 'platform_survey'),
  created_at    timestamptz not null default now(),
  unique (sale_id)
);
alter table public.delivery_feedback enable row level security;
grant select, insert on public.delivery_feedback to apc_app;
create policy delivery_feedback_select on public.delivery_feedback for select to apc_app using (public.can_read_agent_row(agent_id));
create policy delivery_feedback_insert on public.delivery_feedback for insert to apc_app with check (public.is_system());
create trigger delivery_feedback_immutable before update or delete on public.delivery_feedback
  for each row execute function public.tg_block_mutation();

-- ---------------------------------------------------------------- evaluations written by the scoring engine
grant insert on public.evaluations to apc_app;
create policy evaluations_insert on public.evaluations for insert to apc_app with check (public.is_system());
create trigger delivery_feedback_audit after insert or update or delete on public.delivery_feedback
  for each row execute function public.tg_audit();

create or replace function public.mark_report_delivered(p_report uuid)
returns void language plpgsql security definer set search_path = public
as $$
begin
  perform public.assert(public.is_system(), 'system only');
  update public.reports set delivered_telegram_at = now() where id = p_report;
end;
$$;

-- The Telegram chat of the challenge owner (for delivering approvals and reports). System only.
create or replace function public.owner_telegram_chat(p_challenge uuid)
returns bigint language plpgsql stable security definer set search_path = public
as $$
declare v bigint;
begin
  perform public.assert(public.is_system(), 'system only');
  select p.telegram_user_id into v from public.principals p
    join public.principal_roles pr on pr.principal_id = p.id
   where pr.role_code = 'owner' and (pr.challenge_id = p_challenge or pr.challenge_id is null)
     and (pr.expires_at is null or pr.expires_at > now()) and p.is_active and p.telegram_user_id is not null
   order by pr.challenge_id nulls last limit 1;
  return v;
end;
$$;

-- Map a Telegram user to an active human principal (the database still checks ownership on decisions).
create or replace function public.principal_for_telegram(p_telegram_user bigint)
returns uuid language sql stable security definer set search_path = public
as $$ select id from public.principals where telegram_user_id = p_telegram_user and kind = 'human' and is_active
      and public.is_system(); $$;
