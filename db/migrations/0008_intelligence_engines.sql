-- 0008_intelligence_engines.sql
-- Rules for the opportunity, skill and experiment engines, enforced in the database.

-- Scheduled tasks are created idempotently: one per agent and schedule key (e.g. daily:discovery:2026-12-14).
create unique index tasks_schedule_key_uniq on public.tasks(agent_id, (scope ->> 'schedule_key'))
  where scope ? 'schedule_key';

-- ---------------------------------------------------------------- opportunities
-- An opportunity can only be selected with evidence and a realistic customer estimate.
create or replace function public.tg_opportunity_selection_rules()
returns trigger language plpgsql security definer set search_path = public
as $$
declare n integer;
begin
  if new.status in ('selected','active') and (tg_op = 'INSERT' or old.status is distinct from new.status) then
    -- Count real research rows, not the agent-editable evidence_count column.
    select count(*) into n from public.market_research where opportunity_id = new.id;
    if n < 2 then
      raise exception 'opportunity needs at least 2 pieces of research evidence before selection (has %)', n
        using errcode = 'check_violation';
    end if;
    if new.realistic_customers_30d is null then
      raise exception 'opportunity needs a realistic 30-day customer estimate before selection' using errcode = 'check_violation';
    end if;
  end if;
  if new.status = 'rejected' and new.rejection_reason is null then
    raise exception 'rejected opportunities need a rejection_reason' using errcode = 'check_violation';
  end if;
  return new;
end;
$$;
create trigger opportunities_selection_rules before insert or update on public.opportunities
  for each row execute function public.tg_opportunity_selection_rules();

-- evidence_count is maintained by the database when research is linked to an opportunity.
create or replace function public.tg_research_evidence_count()
returns trigger language plpgsql security definer set search_path = public
as $$
begin
  if new.opportunity_id is not null then
    update public.opportunities set evidence_count = evidence_count + 1 where id = new.opportunity_id;
  end if;
  return new;
end;
$$;
create trigger market_research_evidence_count after insert on public.market_research
  for each row execute function public.tg_research_evidence_count();

-- ---------------------------------------------------------------- experiments
alter table public.experiments
  add constraint experiments_learnings_chk check (status not in ('succeeded','failed','stopped') or learnings is not null),
  add constraint experiments_started_chk check (status = 'planned' or started_at is not null);

create or replace function public.experiment_spend(p_experiment uuid)
returns numeric language sql stable security definer set search_path = public
as $$ select coalesce(sum(amount_usd), 0) from public.expenses where experiment_id = p_experiment; $$;

-- Once an experiment has started, its cap and hypothesis are frozen, and closed experiments are final.
create or replace function public.tg_experiment_integrity()
returns trigger language plpgsql security definer set search_path = public
as $$
begin
  if public.is_system() then return new; end if;
  if old.status in ('succeeded','failed','stopped') then
    raise exception 'closed experiments cannot be changed' using errcode = 'check_violation';
  end if;
  if old.status = 'running' and (new.budget_cap_usd is distinct from old.budget_cap_usd
       or new.hypothesis is distinct from old.hypothesis or new.success_metric is distinct from old.success_metric
       or new.target_value is distinct from old.target_value or new.status = 'planned') then
    raise exception 'a running experiment keeps its hypothesis, metric, target and budget cap' using errcode = 'check_violation';
  end if;
  return new;
end;
$$;
create trigger experiments_integrity before update on public.experiments
  for each row execute function public.tg_experiment_integrity();

-- Spending against an experiment can never exceed its cap, and only while it runs.
create or replace function public.tg_expense_experiment_cap()
returns trigger language plpgsql
as $$
declare e public.experiments;
begin
  if new.experiment_id is null then return new; end if;
  select * into e from public.experiments where id = new.experiment_id for update;
  if e.status <> 'running' then
    raise exception 'experiment % is not running', e.id using errcode = 'check_violation';
  end if;
  if public.experiment_spend(e.id) + new.amount_usd > e.budget_cap_usd then
    raise exception 'experiment budget cap exceeded: cap %, spent %, new %', e.budget_cap_usd,
      public.experiment_spend(e.id), new.amount_usd using errcode = 'check_violation';
  end if;
  return new;
end;
$$;
create trigger expenses_experiment_cap before insert on public.expenses
  for each row execute function public.tg_expense_experiment_cap();

-- ---------------------------------------------------------------- skills
-- Capability tests (answers, rubrics, hidden test code) must stay invisible to agents.
revoke select on public.skills from apc_app;
grant select (id, code, name, category, description, half_life_days, created_at) on public.skills to apc_app;

-- Only the capability evaluator may write test results, proficiency or ROI figures.
create or replace function public.tg_guard_skill_verification()
returns trigger language plpgsql security definer set search_path = public
as $$
begin
  if public.is_system() or public.has_role('competition_manager', public.agent_challenge_id(new.agent_id)) then
    return new;
  end if;
  if tg_op = 'INSERT' then
    if new.status in ('verified','failed','depreciated') or new.test_passed or new.verified_by is not null
       or new.test_attempts <> 0 or new.test_score is not null or new.test_evidence is not null
       or new.proficiency is not null or new.revenue_attributed_usd <> 0 or new.learning_cost_usd <> 0 then
      raise exception 'only the capability evaluator may verify skills' using errcode = 'insufficient_privilege';
    end if;
    return new;
  end if;
  if new.status is distinct from old.status and (new.status in ('verified','failed','depreciated') or old.status in ('verified','depreciated'))
     or new.test_passed is distinct from old.test_passed or new.verified_by is distinct from old.verified_by
     or new.verified_at is distinct from old.verified_at or new.test_attempts is distinct from old.test_attempts
     or new.test_score is distinct from old.test_score or new.test_evidence is distinct from old.test_evidence
     or new.proficiency is distinct from old.proficiency or new.revenue_attributed_usd is distinct from old.revenue_attributed_usd
     or new.learning_cost_usd is distinct from old.learning_cost_usd or new.skill_id is distinct from old.skill_id then
    raise exception 'only the capability evaluator may verify skills' using errcode = 'insufficient_privilege';
  end if;
  return new;
end;
$$;

-- Full capability test (with answers and hidden tests) for the evaluator only.
create or replace function public.capability_test_for(p_acquisition uuid)
returns jsonb language plpgsql stable security definer set search_path = public
as $$
declare s public.skill_acquisitions; t jsonb;
begin
  select * into s from public.skill_acquisitions where id = p_acquisition;
  perform public.assert(found, 'not found', 'no_data_found');
  perform public.assert(public.is_system() or public.has_role('competition_manager', public.agent_challenge_id(s.agent_id)),
                        'only the capability evaluator may read capability tests');
  select capability_test into t from public.skills where id = s.skill_id;
  return t;
end;
$$;

-- Skill library with depreciation and capability ROI. Effective proficiency halves every
-- half_life_days without use (since the later of verification and last use).
create or replace view public.agent_skill_library with (security_invoker = true) as
select
  sa.id as acquisition_id, sa.agent_id, s.code as skill_code, s.name as skill_name, s.category,
  sa.status, sa.proficiency, sa.verified_at, sa.last_used_at, s.half_life_days,
  case when sa.status = 'verified' then round(
    sa.proficiency * power(0.5, extract(epoch from (now() - greatest(sa.verified_at, coalesce(sa.last_used_at, sa.verified_at)))) / 86400.0
                            / s.half_life_days)::numeric, 2) end as effective_proficiency,
  sa.learning_cost_usd, sa.revenue_attributed_usd,
  case when sa.learning_cost_usd > 0 then round(sa.revenue_attributed_usd / sa.learning_cost_usd, 2) end as capability_roi
from public.skill_acquisitions sa
join public.skills s on s.id = sa.skill_id;
grant select on public.agent_skill_library to apc_app;

-- Starter skill catalogue. Capability tests are deliberately small; the evaluator also accepts
-- hidden python test suites run in the agent sandbox (type python_tests).
insert into public.skills(code, name, category, description, half_life_days, capability_test) values
('excel.formulas', 'Excel formulas & lookups', 'excel', 'XLOOKUP/INDEX-MATCH, SUMIFS, dynamic arrays', 90,
 '{"type":"quiz","pass_score":80,"questions":[
   {"id":"q1","prompt":"Which Excel function returns the value in column C for the row where column A equals E1, searching exactly, with a default of \"none\"? Give the formula for range A2:A100 / C2:C100.","answer_regex":"(?i)^=?XLOOKUP\\(\\s*E1\\s*,\\s*A2:A100\\s*,\\s*C2:C100\\s*,\\s*\"none\"\\s*(,\\s*0\\s*)?\\)$"},
   {"id":"q2","prompt":"Write a formula that sums B2:B100 where A2:A100 is \"Riyadh\" and C2:C100 is greater than 1000.","answer_regex":"(?i)^=?SUMIFS\\(\\s*B2:B100\\s*,\\s*(A2:A100\\s*,\\s*\"Riyadh\"\\s*,\\s*C2:C100\\s*,\\s*\">1000\"|C2:C100\\s*,\\s*\">1000\"\\s*,\\s*A2:A100\\s*,\\s*\"Riyadh\")\\s*\\)$"}]}'::jsonb),
('powerbi.dax', 'Power BI DAX measures', 'power_bi', 'CALCULATE, filter context, time intelligence', 60,
 '{"type":"llm_rubric","pass_score":75,"brief":"Write DAX measures: (1) Total Sales from Sales[Amount]; (2) Sales YTD using a Date table Dates[Date]; (3) Sales for the Riyadh region (Customers[City]) regardless of other city filters. Explain filter context in two sentences.","rubric":"25 pts each: correct SUM measure; TOTALYTD or CALCULATE+DATESYTD over Dates[Date]; CALCULATE with Customers[City]=\"Riyadh\" that overrides city filters (e.g. REMOVEFILTERS/ALL or boolean filter); accurate explanation of filter context."}'::jsonb),
('python.data', 'Python data processing', 'python', 'pandas cleaning, aggregation, CSV/Excel IO', 60,
 '{"type":"python_tests","pass_score":100,"entrypoint":"solution.py","brief":"Create solution.py with function monthly_totals(path) that reads a CSV with columns date (YYYY-MM-DD) and amount and returns a dict {\"YYYY-MM\": total_float}.","tests":"import csv, tempfile, os\nfrom solution import monthly_totals\n\ndef test_totals():\n    d = tempfile.mkdtemp(); p = os.path.join(d, \"s.csv\")\n    with open(p, \"w\", newline=\"\") as f:\n        w = csv.writer(f); w.writerow([\"date\", \"amount\"]); w.writerows([[\"2026-01-05\", \"10\"], [\"2026-01-20\", \"5.5\"], [\"2026-02-01\", \"3\"]])\n    assert monthly_totals(p) == {\"2026-01\": 15.5, \"2026-02\": 3.0}\n"}'::jsonb),
('marketing.copywriting', 'Conversion copywriting', 'marketing', 'Landing page and offer copy that is honest and specific', 45,
 '{"type":"llm_rubric","pass_score":70,"brief":"Write a landing page hero (headline, subheadline, 3 bullet benefits, call to action) for a Power BI procurement dashboard service for Saudi SMEs, in Arabic and English.","rubric":"20 pts each: specific customer and outcome; benefits concrete and verifiable (no fake claims, guarantees or testimonials); clear CTA; correct Arabic; no misleading or exaggerated statements (deduct all 20 if any fabricated proof)."}'::jsonb),
('automation.n8n', 'n8n workflow automation', 'automation', 'Triggers, HTTP nodes, error handling', 60,
 '{"type":"llm_rubric","pass_score":70,"brief":"Describe an n8n workflow that receives a webhook order, validates fields, appends to Google Sheets, and alerts on failure. List nodes in order with key settings and the error-handling approach.","rubric":"25 pts each: correct trigger (Webhook); validation step (IF/Code); Google Sheets append configuration; error workflow or onError handling with alert."}'::jsonb);
