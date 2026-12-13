#!/usr/bin/env bash
# Apply all migrations in order to $DATABASE_URL (each file in its own transaction).
# Never point this at production without running the test suite against staging first.
set -euo pipefail
: "${DATABASE_URL:?DATABASE_URL is required}"
dir="$(cd "$(dirname "$0")/migrations" && pwd)"
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -q -c "create table if not exists public.schema_migrations (version text primary key, applied_at timestamptz not null default now())"
for f in "$dir"/*.sql; do
  v="$(basename "$f" .sql)"
  if [ "$(psql "$DATABASE_URL" -tA -c "select 1 from public.schema_migrations where version = '$v'")" = "1" ]; then
    continue
  fi
  echo "applying $v"
  psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -q --single-transaction -f "$f" \
       -c "insert into public.schema_migrations(version) values ('$v')"
done
