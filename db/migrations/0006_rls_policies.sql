-- 0006_rls_policies.sql
-- Row Level Security for every table + grants to the application role.
-- Model: RBAC (principal_roles) + ABAC (agent_id/workspace_id/project_id/risk/scope checks).
-- Agents see only their own workspace. Non-competing staff roles read across the challenge.
-- Money only moves through SECURITY DEFINER functions in 0007 (no direct write policies).

-- Writes are allowed only while the agent is active (paused/suspended agents become read-only).
create or replace function public.current_active_agent_id()
returns uuid language sql stable security definer set search_path = public
as $$
  select a.id from public.agents a
  join public.principals p on p.agent_id = a.id and p.is_active
  where p.id = public.current_principal_id() and a.status = 'active';
$$;

create or replace function public.in_challenge(p_challenge uuid)
returns boolean language sql stable security definer set search_path = public
as $$
  select public.is_staff_reader(p_challenge)
      or exists (select 1 from public.agents a where a.id = public.current_agent_id() and a.challenge_id = p_challenge);
$$;

-- Enable RLS everywhere
do $$
declare t text;
begin
  for t in select tablename from pg_tables where schemaname = 'public' loop
    execute format('alter table public.%I enable row level security', t);
  end loop;
end$$;

-- Read access for the app role on all tables; writes granted selectively below.
grant select on all tables in schema public to apc_app;
grant execute on all functions in schema public to apc_app;

-- ------------------------------------------------ agent-private, agent-writable tables
do $$
declare t text;
begin
  foreach t in array array['tasks','opportunities','market_research','projects','experiments',
                           'agent_memory','customers','tool_requests','skill_acquisitions','sales']
  loop
    execute format('grant insert, update on public.%I to apc_app', t);
    execute format($p$create policy %I on public.%I for select to apc_app
                     using (public.can_read_agent_row(agent_id))$p$, t || '_select', t);
    execute format($p$create policy %I on public.%I for insert to apc_app
                     with check (agent_id = public.current_active_agent_id() or public.is_system())$p$, t || '_insert', t);
    execute format($p$create policy %I on public.%I for update to apc_app
                     using (agent_id = public.current_active_agent_id() or public.is_system())
                     with check (agent_id = public.current_active_agent_id() or public.is_system())$p$, t || '_update', t);
  end loop;
end$$;

-- Approval requests: agents create; nobody updates directly (decisions via decide_approval()).
grant insert on public.approval_requests to apc_app;
create policy approval_requests_select on public.approval_requests for select to apc_app
  using (public.can_read_agent_row(agent_id));
create policy approval_requests_insert on public.approval_requests for insert to apc_app
  with check (agent_id = public.current_active_agent_id() and status = 'pending' and decided_by is null);

create policy approval_decisions_select on public.approval_decisions for select to apc_app
  using (exists (select 1 from public.approval_requests r where r.id = approval_request_id
                 and public.can_read_agent_row(r.agent_id)));

-- ------------------------------------------------ agent-private, read-only tables
do $$
declare t text;
begin
  foreach t in array array['budgets','budget_reservations','budget_transactions','expenses','refunds',
                           'profit_ledger','infrastructure_cost_allocations','evaluations',
                           'agent_permissions','agent_profiles','model_usage']
  loop
    execute format($p$create policy %I on public.%I for select to apc_app
                     using (public.can_read_agent_row(agent_id))$p$, t || '_select', t);
  end loop;
end$$;

-- Model usage rows are written by the model router (system principal) only.
grant insert on public.model_usage to apc_app;
create policy model_usage_insert on public.model_usage for insert to apc_app with check (public.is_system());

-- Owner adjusts agent strategy text / objectives; agents adjust their own strategy & objectives.
grant update on public.agent_profiles to apc_app;
create policy agent_profiles_update on public.agent_profiles for update to apc_app
  using (agent_id = public.current_active_agent_id() or public.is_owner(public.agent_challenge_id(agent_id)))
  with check (agent_id = public.current_active_agent_id() or public.is_owner(public.agent_challenge_id(agent_id)));

-- ------------------------------------------------ challenge-level tables
create policy challenges_select on public.challenges for select to apc_app using (public.in_challenge(id));
create policy workspaces_select on public.workspaces for select to apc_app using (public.can_read_workspace(id));
-- Competitor identities are visible inside a challenge (names/codes only; data stays private).
create policy agents_select on public.agents for select to apc_app using (public.in_challenge(challenge_id));
create policy infrastructure_costs_select on public.infrastructure_costs for select to apc_app using (public.in_challenge(challenge_id));

create policy reports_select on public.reports for select to apc_app
  using (public.is_staff_reader(challenge_id) or (agent_id is not null and agent_id = public.current_agent_id()));
grant insert on public.reports to apc_app;
create policy reports_insert on public.reports for insert to apc_app
  with check (public.is_system() or public.has_role('competition_manager', challenge_id) or public.is_owner(challenge_id)
              or (report_type = 'agent_self' and agent_id = public.current_active_agent_id()));

-- Shared knowledge: approved items visible to the challenge; proposals visible to proposer + staff.
grant insert, update on public.shared_knowledge to apc_app;
create policy shared_knowledge_select on public.shared_knowledge for select to apc_app
  using ( public.is_staff_reader(challenge_id)
          or (status = 'approved' and public.in_challenge(challenge_id))
          or (contributed_by_agent is not null and contributed_by_agent = public.current_agent_id()) );
create policy shared_knowledge_insert on public.shared_knowledge for insert to apc_app
  with check (status = 'proposed' and reviewed_by is null
              and contributed_by_agent = public.current_active_agent_id()
              and challenge_id = public.agent_challenge_id(contributed_by_agent));
create policy shared_knowledge_review on public.shared_knowledge for update to apc_app
  using (public.has_role('competition_manager', challenge_id) or public.is_owner(challenge_id))
  with check (public.has_role('competition_manager', challenge_id) or public.is_owner(challenge_id));

-- Catalogues
create policy roles_select on public.roles for select to apc_app using (true);
create policy skills_select on public.skills for select to apc_app using (public.current_principal_id() is not null);
create policy tools_select on public.tools for select to apc_app
  using (is_shared or owner_agent_id = public.current_agent_id()
         or public.is_staff_reader(public.agent_challenge_id(owner_agent_id)));

-- Identity
create policy principals_select on public.principals for select to apc_app
  using (id = public.current_principal_id() or public.has_role('owner') or public.has_role('auditor')
         or public.has_role('competition_manager') or public.has_role('system'));
create policy principal_roles_select on public.principal_roles for select to apc_app
  using (principal_id = public.current_principal_id() or public.has_role('owner') or public.has_role('auditor'));

-- Audit log: oversight roles only. Agents cannot read anyone's audit trail.
create policy audit_logs_select on public.audit_logs for select to apc_app
  using (public.has_role('owner') or public.has_role('auditor') or public.has_role('competition_manager'));
