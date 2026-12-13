-- 0003_work_intelligence.sql
-- Approvals, permissions (ABAC), projects, opportunities, research, tasks, experiments,
-- skills, tools, memory and shared knowledge.
-- Every agent-owned row carries (agent_id, workspace_id) with a composite FK to agents,
-- which makes it impossible to file a row into another agent's workspace.

-- ---------------------------------------------------------------- approvals
create table public.approval_requests (
  id                        uuid primary key default gen_random_uuid(),
  challenge_id              uuid not null references public.challenges(id),
  agent_id                  uuid not null,
  workspace_id              uuid not null,
  request_type              text not null check (request_type in (
                              'budget_increase','paid_subscription','credential_access','financial_commitment',
                              'contract','high_risk_action','production_change','policy_exception',
                              'tool','skill','permission','revenue_reinvestment')),
  requested_resource        text not null,                       -- (2) required resource or permission
  requested_permission_code text,                                -- for permission/tool/credential grants
  requested_duration        interval check (requested_duration is null or requested_duration > interval '0'),
  business_justification    text not null check (length(business_justification) >= 20),   -- (3)
  current_limitation        text not null,                       -- (4)
  expected_cost_usd         numeric(14,2) not null check (expected_cost_usd >= 0),          -- (5)
  expected_benefit_usd      numeric(14,2) check (expected_benefit_usd >= 0),               -- (6)
  expected_benefit          text not null,
  alternatives              jsonb not null default '[]'::jsonb check (jsonb_typeof(alternatives) = 'array'), -- (7)
  risk_level                smallint not null check (risk_level between 1 and 5),        -- (8)
  risk_assessment           text not null,
  expected_implementation_time text not null,                    -- (9)
  rejection_consequences    text not null,                       -- (10)
  status                    text not null default 'pending'
                            check (status in ('pending','approved','rejected','needs_info','expired','cancelled')),
  decided_by                uuid references public.principals(id),
  decided_at                timestamptz,
  decision_channel          text check (decision_channel in ('dashboard','telegram')),
  decision_note             text,
  expires_at                timestamptz not null default (now() + interval '7 days'),
  created_by                uuid references public.principals(id) default public.current_principal_id(),
  created_at                timestamptz not null default now(),
  updated_at                timestamptz not null default now(),
  foreign key (agent_id, workspace_id) references public.agents(id, workspace_id),
  foreign key (agent_id, challenge_id) references public.agents(id, challenge_id),
  constraint approval_decided_chk check (
    status not in ('approved','rejected','needs_info')
    or (decided_by is not null and decided_at is not null and decision_channel is not null)),
  constraint approval_budget_amount_chk check (request_type <> 'budget_increase' or expected_cost_usd > 0)
);
create index approval_requests_status_idx on public.approval_requests(challenge_id, status, created_at);
create index approval_requests_agent_idx on public.approval_requests(agent_id, created_at desc);
create trigger approval_requests_updated_at before update on public.approval_requests for each row execute function public.tg_set_updated_at();

-- Append-only history of every decision, whichever channel it came from.
create table public.approval_decisions (
  id                   uuid primary key default gen_random_uuid(),
  approval_request_id  uuid not null references public.approval_requests(id),
  decision             text not null check (decision in ('approved','rejected','needs_info')),
  decided_by           uuid not null references public.principals(id),
  channel              text not null check (channel in ('dashboard','telegram')),
  channel_message_ref  text,
  note                 text,
  created_at           timestamptz not null default now()
);
create index approval_decisions_req_idx on public.approval_decisions(approval_request_id);
create trigger approval_decisions_immutable before update or delete on public.approval_decisions
  for each row execute function public.tg_block_mutation();

-- ---------------------------------------------------------- permissions (ABAC)
create table public.agent_permissions (
  id                   uuid primary key default gen_random_uuid(),
  agent_id             uuid not null,
  workspace_id         uuid not null,
  permission_code      text not null check (permission_code ~ '^[a-z0-9_.:-]+$'),  -- e.g. tool:web_fetch, net:api.stripe.com
  resource_type        text not null check (resource_type in ('tool','network','credential','budget','integration','data','action')),
  project_id           uuid,                                     -- optional narrowing to one project
  max_risk_level       smallint not null default 2 check (max_risk_level between 1 and 5),
  scope                jsonb not null default '{}'::jsonb,       -- task scope, rate limits, domains...
  approval_request_id  uuid references public.approval_requests(id),
  granted_by           uuid references public.principals(id),
  valid_from           timestamptz not null default now(),
  expires_at           timestamptz,                              -- null = standing baseline permission
  revoked_at           timestamptz,
  created_at           timestamptz not null default now(),
  foreign key (agent_id, workspace_id) references public.agents(id, workspace_id),
  constraint agent_permissions_window_chk check (expires_at is null or expires_at > valid_from),
  -- Anything above risk level 2 must be temporary and tied to an approval.
  constraint agent_permissions_high_risk_chk check (max_risk_level <= 2 or (expires_at is not null and approval_request_id is not null))
);
create index agent_permissions_lookup_idx on public.agent_permissions(agent_id, permission_code) where revoked_at is null;

-- ----------------------------------------------------------- opportunities
create table public.opportunities (
  id                        uuid primary key default gen_random_uuid(),
  agent_id                  uuid not null,
  workspace_id              uuid not null,
  title                     text not null,
  description               text,
  market                    text not null check (market in ('SA','GLOBAL','BOTH')),
  business_model            text,
  -- 0..10 each; for "inverse" criteria 10 means favorable (low competition, low cost, low risk)
  score_demand              smallint not null check (score_demand between 0 and 10),
  score_willingness_to_pay  smallint not null check (score_willingness_to_pay between 0 and 10),
  score_competition         smallint not null check (score_competition between 0 and 10),
  score_entry_barriers      smallint not null check (score_entry_barriers between 0 and 10),
  score_startup_cost        smallint not null check (score_startup_cost between 0 and 10),
  score_time_to_revenue     smallint not null check (score_time_to_revenue between 0 and 10),
  score_margin              smallint not null check (score_margin between 0 and 10),
  score_recurring           smallint not null check (score_recurring between 0 and 10),
  score_scalability         smallint not null check (score_scalability between 0 and 10),
  score_skill_fit           smallint not null check (score_skill_fit between 0 and 10),
  score_legal_platform      smallint not null check (score_legal_platform between 0 and 10),
  score_risk                smallint not null check (score_risk between 0 and 10),
  -- Weighted total 0..100. Weights documented in docs/07-financial-rules.md §Opportunity scoring.
  total_score numeric(5,1) generated always as (
      ( score_demand*12 + score_willingness_to_pay*14 + score_competition*8 + score_entry_barriers*6
      + score_startup_cost*8 + score_time_to_revenue*12 + score_margin*10 + score_recurring*8
      + score_scalability*6 + score_skill_fit*6 + score_legal_platform*5 + score_risk*5 )::numeric / 10.0
  ) stored,
  evidence_count            integer not null default 0 check (evidence_count >= 0),
  realistic_customers_30d   integer check (realistic_customers_30d >= 0),   -- not theoretical market size
  status                    text not null default 'identified'
                            check (status in ('identified','researching','validated','selected','active','rejected','abandoned')),
  rejection_reason          text,
  created_at                timestamptz not null default now(),
  updated_at                timestamptz not null default now(),
  foreign key (agent_id, workspace_id) references public.agents(id, workspace_id),
  unique (id, agent_id)
);
create index opportunities_agent_idx on public.opportunities(agent_id, status, total_score desc);
create trigger opportunities_updated_at before update on public.opportunities for each row execute function public.tg_set_updated_at();

create table public.market_research (
  id              uuid primary key default gen_random_uuid(),
  agent_id        uuid not null,
  workspace_id    uuid not null,
  opportunity_id  uuid,
  topic           text not null,
  market          text not null check (market in ('SA','GLOBAL','BOTH')),
  source_url      text,
  source_type     text check (source_type in ('web','marketplace','interview','survey','dataset','experiment','other')),
  summary         text not null,
  evidence        jsonb not null default '{}'::jsonb,
  confidence      smallint check (confidence between 1 and 5),
  shareable       boolean not null default false,   -- may be proposed to shared knowledge
  created_at      timestamptz not null default now(),
  foreign key (agent_id, workspace_id) references public.agents(id, workspace_id),
  foreign key (opportunity_id, agent_id) references public.opportunities(id, agent_id)
);
create index market_research_agent_idx on public.market_research(agent_id, created_at desc);

-- ---------------------------------------------------------------- projects
create table public.projects (
  id              uuid primary key default gen_random_uuid(),
  agent_id        uuid not null,
  workspace_id    uuid not null,
  opportunity_id  uuid,
  name            text not null,
  description     text,
  business_model  text,
  status          text not null default 'planning'
                  check (status in ('planning','building','launched','selling','paused','stopped','completed')),
  stop_reason     text,
  created_at      timestamptz not null default now(),
  updated_at      timestamptz not null default now(),
  foreign key (agent_id, workspace_id) references public.agents(id, workspace_id),
  foreign key (opportunity_id, agent_id) references public.opportunities(id, agent_id),
  unique (id, agent_id),
  unique (agent_id, name)
);
create trigger projects_updated_at before update on public.projects for each row execute function public.tg_set_updated_at();

alter table public.agent_permissions
  add constraint agent_permissions_project_fk foreign key (project_id, agent_id) references public.projects(id, agent_id);

-- ------------------------------------------------------------------- tasks
create table public.tasks (
  id              uuid primary key default gen_random_uuid(),
  agent_id        uuid not null,
  workspace_id    uuid not null,
  project_id      uuid,
  parent_task_id  uuid references public.tasks(id),
  title           text not null,
  description     text,
  task_type       text not null default 'general'
                  check (task_type in ('research','build','marketing','sales','delivery','learning','finance','ops','general')),
  status          text not null default 'queued'
                  check (status in ('queued','running','blocked','waiting_approval','done','failed','cancelled')),
  priority        smallint not null default 3 check (priority between 1 and 5),
  risk_level      smallint not null default 1 check (risk_level between 1 and 5),
  scope           jsonb not null default '{}'::jsonb,
  blocked_reason  text,
  approval_request_id uuid references public.approval_requests(id),
  attempts        integer not null default 0 check (attempts >= 0),
  max_attempts    integer not null default 3 check (max_attempts between 1 and 20),
  run_after       timestamptz not null default now(),
  locked_by       text,
  locked_at       timestamptz,
  started_at      timestamptz,
  finished_at     timestamptz,
  result          jsonb,
  created_at      timestamptz not null default now(),
  updated_at      timestamptz not null default now(),
  foreign key (agent_id, workspace_id) references public.agents(id, workspace_id),
  foreign key (project_id, agent_id) references public.projects(id, agent_id),
  constraint tasks_blocked_reason_chk check (status not in ('blocked','waiting_approval') or blocked_reason is not null)
);
-- Queue index for SELECT ... FOR UPDATE SKIP LOCKED workers
create index tasks_queue_idx on public.tasks(agent_id, priority, run_after) where status = 'queued';
create index tasks_project_idx on public.tasks(project_id);
create trigger tasks_updated_at before update on public.tasks for each row execute function public.tg_set_updated_at();

-- ------------------------------------------------------------- experiments
create table public.experiments (
  id              uuid primary key default gen_random_uuid(),
  agent_id        uuid not null,
  workspace_id    uuid not null,
  project_id      uuid,
  hypothesis      text not null,
  success_metric  text not null,
  target_value    numeric,
  budget_cap_usd  numeric(14,2) not null default 0 check (budget_cap_usd >= 0),
  status          text not null default 'planned'
                  check (status in ('planned','running','succeeded','failed','stopped')),
  observed_value  numeric,
  learnings       text,
  started_at      timestamptz,
  ended_at        timestamptz,
  created_at      timestamptz not null default now(),
  updated_at      timestamptz not null default now(),
  foreign key (agent_id, workspace_id) references public.agents(id, workspace_id),
  foreign key (project_id, agent_id) references public.projects(id, agent_id),
  unique (id, agent_id),
  constraint experiments_end_chk check (status not in ('succeeded','failed','stopped') or ended_at is not null)
);
create trigger experiments_updated_at before update on public.experiments for each row execute function public.tg_set_updated_at();

-- ------------------------------------------------------------------ skills
create table public.skills (
  id          uuid primary key default gen_random_uuid(),
  code        text not null unique check (code ~ '^[a-z0-9_.-]+$'),
  name        text not null,
  category    text not null check (category in (
                'programming','ai_llm','marketing','sales','business_development','data_analytics','excel',
                'power_bi','python','javascript','apis','automation','ui_ux','financial_analysis',
                'market_research','customer_acquisition','other')),
  description text,
  -- Definition of the capability test an agent must pass (executed by the platform, not self-graded)
  capability_test jsonb not null default '{}'::jsonb,
  half_life_days integer not null default 60 check (half_life_days > 0),   -- skill depreciation
  created_at  timestamptz not null default now()
);

create table public.skill_acquisitions (
  id                 uuid primary key default gen_random_uuid(),
  agent_id           uuid not null,
  workspace_id       uuid not null,
  skill_id           uuid not null references public.skills(id),
  opportunity_id     uuid,
  status             text not null default 'identified'
                     check (status in ('identified','planned','learning','testing','verified','failed','depreciated')),
  gap_analysis       text,
  learning_plan      jsonb not null default '{}'::jsonb,
  resources          jsonb not null default '[]'::jsonb,   -- docs/tutorials found (free vs paid evaluated)
  learning_budget_usd numeric(14,2) not null default 0 check (learning_budget_usd >= 0),
  learning_cost_usd  numeric(14,2) not null default 0 check (learning_cost_usd >= 0),
  test_attempts      integer not null default 0 check (test_attempts >= 0),
  test_passed        boolean not null default false,
  test_score         numeric(5,2) check (test_score between 0 and 100),
  test_evidence      jsonb,
  verified_by        uuid references public.principals(id),
  verified_at        timestamptz,
  proficiency        numeric(5,2) check (proficiency between 0 and 100),
  revenue_attributed_usd numeric(14,2) not null default 0,     -- capability ROI numerator
  last_used_at       timestamptz,
  created_at         timestamptz not null default now(),
  updated_at         timestamptz not null default now(),
  foreign key (agent_id, workspace_id) references public.agents(id, workspace_id),
  foreign key (opportunity_id, agent_id) references public.opportunities(id, agent_id),
  constraint skill_verified_requires_test_chk check (
    status <> 'verified' or (test_passed and verified_at is not null and verified_by is not null and test_evidence is not null))
);
create unique index skill_acq_one_open_per_skill on public.skill_acquisitions(agent_id, skill_id) where status not in ('failed','depreciated');
create trigger skill_acquisitions_updated_at before update on public.skill_acquisitions for each row execute function public.tg_set_updated_at();

-- Agents must never mark their own skills as verified.
create or replace function public.tg_guard_skill_verification()
returns trigger language plpgsql security definer set search_path = public
as $$
begin
  if (new.status = 'verified' or new.test_passed or new.verified_by is not null)
     and not (public.is_system() or public.has_role('competition_manager', public.agent_challenge_id(new.agent_id))) then
    if tg_op = 'INSERT' or new.status is distinct from old.status or new.test_passed is distinct from old.test_passed
       or new.verified_by is distinct from old.verified_by then
      raise exception 'only the capability evaluator may verify skills' using errcode = 'insufficient_privilege';
    end if;
  end if;
  return new;
end;
$$;
create trigger skill_acquisitions_guard before insert or update on public.skill_acquisitions
  for each row execute function public.tg_guard_skill_verification();

-- ------------------------------------------------------------------- tools
create table public.tools (
  id                 uuid primary key default gen_random_uuid(),
  code               text not null unique check (code ~ '^[a-z0-9_.-]+$'),
  name               text not null,
  description        text,
  risk_level         smallint not null check (risk_level between 1 and 5),
  requires_approval  boolean not null default false,
  is_shared          boolean not null default true,       -- reusable platform tool vs agent-built
  owner_agent_id     uuid references public.agents(id),   -- agent-built tools stay private by default
  network_domains    text[] not null default '{}',
  config             jsonb not null default '{}'::jsonb,
  status             text not null default 'active' check (status in ('active','disabled','review')),
  created_at         timestamptz not null default now(),
  updated_at         timestamptz not null default now(),
  constraint tools_owner_chk check (is_shared or owner_agent_id is not null),
  constraint tools_high_risk_chk check (risk_level < 4 or requires_approval)
);
create trigger tools_updated_at before update on public.tools for each row execute function public.tg_set_updated_at();

create table public.tool_requests (
  id                   uuid primary key default gen_random_uuid(),
  agent_id             uuid not null,
  workspace_id         uuid not null,
  tool_id              uuid references public.tools(id),
  requested_tool_name  text,
  purpose              text not null,
  status               text not null default 'pending' check (status in ('pending','approved','rejected','built','cancelled')),
  approval_request_id  uuid references public.approval_requests(id),
  created_at           timestamptz not null default now(),
  updated_at           timestamptz not null default now(),
  foreign key (agent_id, workspace_id) references public.agents(id, workspace_id),
  constraint tool_requests_target_chk check (tool_id is not null or requested_tool_name is not null)
);
create trigger tool_requests_updated_at before update on public.tool_requests for each row execute function public.tg_set_updated_at();

-- ----------------------------------------------------------------- memory
create table public.agent_memory (
  id            uuid primary key default gen_random_uuid(),
  agent_id      uuid not null,
  workspace_id  uuid not null,
  memory_type   text not null check (memory_type in ('episodic','semantic','procedural','reflection')),
  key           text,
  content       text not null,
  metadata      jsonb not null default '{}'::jsonb,
  importance    smallint not null default 3 check (importance between 1 and 5),
  expires_at    timestamptz,
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now(),
  foreign key (agent_id, workspace_id) references public.agents(id, workspace_id)
);
create index agent_memory_agent_idx on public.agent_memory(agent_id, memory_type, importance desc, created_at desc);
create unique index agent_memory_key_uniq on public.agent_memory(agent_id, key) where key is not null;
create trigger agent_memory_updated_at before update on public.agent_memory for each row execute function public.tg_set_updated_at();

-- Shared knowledge: governed. Agents propose; manager approves; then every agent may read.
-- Must never contain customer data, private plans, or financial records.
create table public.shared_knowledge (
  id                     uuid primary key default gen_random_uuid(),
  challenge_id           uuid not null references public.challenges(id),
  contributed_by_agent   uuid references public.agents(id),
  category               text not null check (category in ('public_research','tool','how_to','platform_policy','general')),
  title                  text not null,
  content                text not null,
  source_urls            text[] not null default '{}',
  status                 text not null default 'proposed' check (status in ('proposed','approved','rejected','retired')),
  reviewed_by            uuid references public.principals(id),
  reviewed_at            timestamptz,
  review_note            text,
  created_at             timestamptz not null default now(),
  updated_at             timestamptz not null default now(),
  constraint shared_knowledge_review_chk check (status in ('proposed') or (reviewed_by is not null and reviewed_at is not null))
);
create index shared_knowledge_status_idx on public.shared_knowledge(challenge_id, status);
create trigger shared_knowledge_updated_at before update on public.shared_knowledge for each row execute function public.tg_set_updated_at();

-- ABAC check used by the tool gateway before executing any tool call.
create or replace function public.agent_has_permission(
  p_agent uuid, p_permission text, p_resource_type text, p_risk smallint, p_project uuid default null)
returns boolean
language sql stable security definer set search_path = public
as $$
  select exists (
    select 1 from public.agent_permissions ap
    join public.agents a on a.id = ap.agent_id and a.status = 'active'
    where ap.agent_id = p_agent
      and public.can_read_agent_row(p_agent)
      and ap.permission_code = p_permission
      and ap.resource_type = p_resource_type
      and ap.revoked_at is null
      and ap.valid_from <= now()
      and (ap.expires_at is null or ap.expires_at > now())
      and ap.max_risk_level >= p_risk
      and (ap.project_id is null or ap.project_id = p_project)
  );
$$;
