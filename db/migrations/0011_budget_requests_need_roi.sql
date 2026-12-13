-- 0011_budget_requests_need_roi.sql
-- Owner instruction (2026-12-13, with D-022): an agent that wants a larger budget must first
-- analyse the opportunity and its expected return. Budget increase and above-cap reinvestment
-- requests must name a researched opportunity (>= 2 research records) and state the expected
-- USD benefit; the expected ROI is computed and shown to the owner.

alter table public.approval_requests
  add column opportunity_id uuid,
  add column expected_roi numeric(10,2) generated always as (
    case when expected_cost_usd > 0 and expected_benefit_usd is not null
         then round((expected_benefit_usd - expected_cost_usd) / expected_cost_usd, 2) end) stored,
  add constraint approval_requests_opportunity_fk foreign key (opportunity_id, agent_id)
    references public.opportunities(id, agent_id);

create or replace function public.tg_budget_request_needs_analysis()
returns trigger language plpgsql security definer set search_path = public
as $$
declare n integer;
begin
  if new.request_type not in ('budget_increase','revenue_reinvestment') then
    return new;
  end if;
  if new.opportunity_id is null then
    raise exception 'budget requests must name the analysed opportunity (opportunity_id)' using errcode = 'check_violation';
  end if;
  select count(*) into n from public.market_research where opportunity_id = new.opportunity_id;
  if n < 2 then
    raise exception 'budget requests need an opportunity with at least 2 research records (has %)', n
      using errcode = 'check_violation';
  end if;
  if new.expected_benefit_usd is null or new.expected_cost_usd <= 0 then
    raise exception 'budget requests need expected_cost_usd > 0 and expected_benefit_usd for the ROI'
      using errcode = 'check_violation';
  end if;
  return new;
end;
$$;
create trigger approval_requests_budget_analysis before insert on public.approval_requests
  for each row execute function public.tg_budget_request_needs_analysis();
