#!/usr/bin/env bash
# Back up the platform database (public schema) and prove the backup restores.
#
#   BACKUP_SOURCE_DSN    database to back up (secret; never printed)
#   RESTORE_ADMIN_DSN    a scratch PostgreSQL 17 server to restore into (CI service container)
#   BACKUP_PASSPHRASE    optional; when set, the dump is encrypted (AES-256, gpg) for upload
#   BACKUP_LABEL         name prefix for the file, e.g. apc-staging
#   PG_IMAGE             client tools image (default postgres:17, same major as Supabase)
#
# Output: backup-out/<label>-<UTC time>.dump.gpg (only when encrypted) and a restore report.
# The plain dump never leaves the runner: it is deleted at the end.
set -euo pipefail

: "${BACKUP_SOURCE_DSN:?BACKUP_SOURCE_DSN is required}"
: "${RESTORE_ADMIN_DSN:?RESTORE_ADMIN_DSN is required}"
LABEL="${BACKUP_LABEL:-apc}"
PG_IMAGE="${PG_IMAGE:-postgres:17}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT="$(pwd)/backup-out"
mkdir -p "$OUT"
chmod 700 "$OUT"
DUMP="$OUT/$LABEL-$STAMP.dump"
trap 'rm -f "$DUMP"' EXIT

pg() {  # run a PostgreSQL client tool from the pinned image; DSNs travel as env vars, not argv
  docker run --rm --network host -e SRC="$BACKUP_SOURCE_DSN" -e ADM="$RESTORE_ADMIN_DSN" \
    -v "$OUT:/out" --user "$(id -u):$(id -g)" "$PG_IMAGE" sh -c "$1"
}

echo "== dump public schema"
pg 'pg_dump -d "$SRC" --format=custom --schema=public --no-owner --no-privileges -f /out/'"$(basename "$DUMP")"
echo "dump size: $(du -h "$DUMP" | cut -f1)"

echo "== restore into a scratch database"
pg 'psql -v ON_ERROR_STOP=1 -q -d "$ADM" <<SQL
drop database if exists restore_check with (force);
create database restore_check;
do \$\$ begin
  if not exists (select 1 from pg_roles where rolname = '\''apc_app'\'') then create role apc_app nologin; end if;
  if not exists (select 1 from pg_roles where rolname = '\''anon'\'') then create role anon nologin; end if;
  if not exists (select 1 from pg_roles where rolname = '\''authenticated'\'') then create role authenticated nologin; end if;
end \$\$;
SQL'
pg 'R="${ADM%/*}/restore_check"; psql -q -d "$R" -c "drop schema public cascade" &&
    pg_restore --exit-on-error --no-owner --no-privileges -d "$R" /out/'"$(basename "$DUMP")"

echo "== compare restored copy with the source"
BACKUP_RESTORED_DSN="${RESTORE_ADMIN_DSN%/*}/restore_check" python scripts/backup_verify.py

if [ -n "${BACKUP_PASSPHRASE:-}" ]; then
  echo "== encrypt"
  printf '%s' "$BACKUP_PASSPHRASE" | gpg --batch --yes --quiet --pinentry-mode loopback --passphrase-fd 0 \
    --symmetric --cipher-algo AES256 -o "$DUMP.gpg" "$DUMP"
  sha256sum "$DUMP.gpg" | sed "s#$OUT/##" > "$DUMP.gpg.sha256"
  echo "encrypted: $(basename "$DUMP.gpg")"
else
  echo "BACKUP_PASSPHRASE is not set: the restore check ran, but no backup file is kept."
fi
