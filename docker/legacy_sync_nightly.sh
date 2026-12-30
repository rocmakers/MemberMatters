#!/usr/bin/env bash
# Nightly add-only legacy member sync, run by cron on the Docker host.
# Usage: legacy_sync_nightly.sh [compose-project]
set -euo pipefail
umask 077

project=${1:-membermatters-staging}
root=$HOME/$project-backups/nightly
dir=$root/$(date +%Y%m%d-%H%M%S)

exec 9>"$HOME/.$project-legacy-sync.lock"
flock -n 9 || { echo "$(date -Is) skipped: previous run still active"; exit 1; }
trap 'echo "$(date -Is) FAILED, see $dir"' ERR

mkdir -p "$dir"
docker exec "$project-mm-postgres-1" \
    sh -c 'pg_dump -U "$POSTGRES_USER" -d "${POSTGRES_DB:-$POSTGRES_USER}" -Fc' \
    >"$dir/db.dump"
docker exec "$project-mm-webapp-1" python manage.py legacy_sync --apply \
    >"$dir/report.json" 2>"$dir/error.log"
echo "$(date -Is) ok $dir"

find "$root" -mindepth 1 -maxdepth 1 -type d -mtime +30 -exec rm -rf {} +
