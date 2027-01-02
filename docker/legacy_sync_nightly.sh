#!/usr/bin/env bash
# Nightly add-only legacy member sync, run by cron on the Docker host.
# Usage: legacy_sync_nightly.sh [compose-project]
set -euo pipefail
umask 077

project=${1:-membermatters-staging}
backups=$HOME/$project-backups
root=$backups/nightly
dir=$root/$(date +%Y%m%d-%H%M%S)

# Cron opens the log before this script sets its umask.
if [[ -f "$backups/nightly.log" && ! -L "$backups/nightly.log" ]]; then
    chmod 600 "$backups/nightly.log"
fi

exec 9>"$HOME/.$project-legacy-sync.lock"
flock -n 9 || { echo "$(date +%FT%T%z) skipped: previous run still active"; exit 1; }
step="backup"
trap 'echo "$(date +%FT%T%z) FAILED during $step, see $dir" >&2' ERR

mkdir -p "$dir"
docker exec "$project-mm-postgres-1" \
    sh -c 'pg_dump -U "$POSTGRES_USER" -d "${POSTGRES_DB:-$POSTGRES_USER}" -Fc' \
    >"$dir/db.dump" 2>"$dir/error.log"
step="legacy sync"
docker exec "$project-mm-webapp-1" python manage.py legacy_sync --apply \
    >"$dir/report.json" 2>>"$dir/error.log"

# Use the webapp's Python so the host needs no JSON tools. Only print counts.
step="summary (sync already completed)"
echo "$(date +%FT%T%z) Legacy sync completed, see $dir/report.json"
docker exec -i "$project-mm-webapp-1" python -c '
import json
import sys
from collections import Counter

report = json.load(sys.stdin)
counts = report["counts"]
issues = Counter(issue["code"] for issue in report["issues"])
for code in ("duplicate_email_owner_approved", "duplicate_email_synthetic_fallback"):
    issues.pop(code, None)

review = bool(issues)
for label, count in (
    ("Source members", counts["source_members"]),
    ("Existing members skipped", counts.get("member_skipped_existing", 0)),
    ("New members created", counts.get("member_created", 0)),
    ("Households created", counts.get("household_created", 0)),
    ("Missing emails", issues.pop("new_member_missing_email", 0)),
    ("Fob conflicts", issues.pop("rfid_owned_by_other_member", 0)),
    ("Households needing review", issues.pop("household_needs_review", 0)),
    ("Other issues", sum(issues.values())),
):
    print(f"  {label:<26} {count:>6d}")
if review:
    print("  MANUAL REVIEW REQUIRED")
' <"$dir/report.json" 2>>"$dir/error.log"

step="backup cleanup"
find "$root" -mindepth 1 -maxdepth 1 -type d -mtime +30 -exec rm -rf {} +
