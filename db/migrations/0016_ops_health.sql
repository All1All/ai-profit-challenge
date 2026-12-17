-- 0016: health-check history for monitoring and backups (Phase 7).
-- Written only by the monitoring/backup jobs, which connect as the database owner (not apc_app).
-- The owner, auditor and Competition Manager can read it through the application role.

create table public.ops_health_runs (
  id          uuid primary key default gen_random_uuid(),
  checked_at  timestamptz not null default now(),
  source      text not null check (source in ('monitor', 'backup')),
  ok          boolean not null,
  findings    jsonb not null default '[]'::jsonb check (jsonb_typeof(findings) = 'array'),
  fingerprint text not null,
  notified    boolean not null default false
);
create index ops_health_runs_recent_idx on public.ops_health_runs (source, checked_at desc);

alter table public.ops_health_runs enable row level security;
create policy ops_health_runs_select on public.ops_health_runs for select to apc_app
  using (public.has_role('owner') or public.has_role('auditor') or public.has_role('competition_manager'));
grant select on public.ops_health_runs to apc_app;

-- History is append-only, like the other logs.
create trigger ops_health_runs_no_update before update or delete on public.ops_health_runs
  for each row execute function public.tg_block_mutation();
