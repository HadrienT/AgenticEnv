#!/usr/bin/env bash
# Makes `agenticenv_eval`, the copy of the base that search is measured on (docs/runbook.md,
# "Measuring search"), from the last dump. Never writes to the production base.
#
#   bash infra/scripts/kbase-eval-copy.sh             # refuses when a copy exists
#   bash infra/scripts/kbase-eval-copy.sh --replace   # drops the old copy at the end
#   bash infra/scripts/kbase-eval-copy.sh --keep-old  # renames it agenticenv_eval_old instead
#
# The new copy is restored under another name and takes `agenticenv_eval` once complete: a
# restore that fails leaves the old one as it was. The old one holds a past state of the base and
# the log of the searches made on it; the measurements themselves are JSON files, kept elsewhere.
set -euo pipefail

COPY=agenticenv_eval
RESTORING=agenticenv_eval_restoring
OLD=agenticenv_eval_old
MARGIN_GB=8   # left free on the disk after the restore

then_old="${1:-}"
case "$then_old" in
  "" | --replace | --keep-old) ;;
  *) echo "usage: $0 [--replace | --keep-old]" >&2; exit 2 ;;
esac

cd "$(dirname "${BASH_SOURCE[0]}")/../.."
set -a; . ./.env; set +a
if [[ "$AGX_DB_NAME" == "$COPY"* ]]; then
  echo "refusing to run: .env names $AGX_DB_NAME as the production base" >&2
  exit 2
fi

pg() {  # a PostgreSQL client in the container, as the administrator
  docker exec -i -e PGPASSWORD="$AGX_DB_ADMIN_PASSWORD" \
    -e PGOPTIONS="-c maintenance_work_mem=1GB -c max_parallel_maintenance_workers=0" \
    agenticenv-postgres "$@"
}
query() {  # database, statement
  pg psql -v ON_ERROR_STOP=1 -U "$AGX_DB_ADMIN_USER" -d "$1" -Atqc "$2" </dev/null
}
exists() { [ -n "$(query postgres "SELECT 1 FROM pg_database WHERE datname = '$1'")" ]; }

dir="${AGX_BACKUP_DIR:-$HOME/backups/agenticenv}"
dump="$(find "$dir" -maxdepth 1 -name "$AGX_DB_NAME-*.dump" -printf '%T@ %p\n' 2>/dev/null \
  | sort -rn | head -n 1 | cut -d' ' -f2-)"
if [ -z "$dump" ]; then
  echo "refusing to run: no dump of $AGX_DB_NAME in $dir" >&2
  exit 2
fi
pg pg_restore --list <"$dump" >/dev/null   # a dump cut short stops here, the old copy intact

if exists "$COPY" && [ -z "$then_old" ]; then
  echo "refusing to run: $COPY exists; --replace drops it, --keep-old renames it $OLD" >&2
  exit 2
fi
if [ "$then_old" = --keep-old ] && exists "$OLD"; then
  echo "refusing to run: $OLD already exists" >&2
  exit 2
fi
if exists "$RESTORING"; then
  echo "refusing to run: $RESTORING exists, another restore runs or was cut" >&2
  exit 2
fi

data_dir="$(query postgres "SHOW data_directory")"
free="$(pg df -B1 --output=avail "$data_dir" </dev/null | tail -n 1 | tr -d ' ')"
needed="$(query postgres "SELECT pg_database_size('$AGX_DB_NAME')")"
echo "dump: $dump ($(du -h "$dump" | cut -f1)); base: $((needed >> 20)) MB; free: $((free >> 20)) MB"
if [ $((free - needed)) -lt $((MARGIN_GB << 30)) ]; then
  echo "refusing to run: less than $MARGIN_GB GB would be left on the disk" >&2
  exit 2
fi

# Only the unfinished copy, which this run made: an error never touches another database.
cleanup() {
  trap - EXIT
  query postgres "DROP DATABASE IF EXISTS $RESTORING" || true
  echo "failed: the previous state of $COPY is unchanged" >&2
}
trap cleanup EXIT
query postgres "CREATE DATABASE $RESTORING TEMPLATE template0"
echo "$(date -Is) restoring; the vector index takes most of the time"
pg pg_restore --exit-on-error -U "$AGX_DB_ADMIN_USER" -d "$RESTORING" <"$dump"
query "$RESTORING" "ANALYZE"
chunks="$(query "$RESTORING" "SELECT count(*) FROM kb.chunks")"
[ "$chunks" -gt 0 ]

# Both fail, on purpose, while something is connected to the old copy.
if exists "$COPY"; then
  if [ "$then_old" = --keep-old ]; then
    query postgres "ALTER DATABASE $COPY RENAME TO $OLD"
    echo "the old copy is now $OLD"
  else
    query postgres "DROP DATABASE $COPY"
    echo "dropped the old $COPY"
  fi
fi
trap - EXIT
query postgres "ALTER DATABASE $RESTORING RENAME TO $COPY"
echo "$(date -Is) $COPY ready: $chunks chunks"
