#!/usr/bin/env bash
# Offline, operator-controlled ephemeral restore. Does not use any existing database.
set -euo pipefail
umask 077
if [[ $# != 2 || $(id -u) == 0 ]]; then
  echo 'Usage (non-root, trusted Linux): rehearse_restore.sh BOT_ARCHIVE.age PRIVATE_IDENTITY' >&2
  exit 1
fi
archive=$(realpath "$1")
identity=$(realpath "$2")
[[ -f "$archive" && -f "$identity" ]] || exit 1
[[ $(stat -c %s "$archive") -le 10485760 ]] || exit 1
[[ $(stat -c %a "$identity") == 600 || $(stat -c %a "$identity") == 400 ]] || {
  echo 'Private identity must have mode 600 or 400.' >&2; exit 1;
}
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
for binary in age initdb pg_ctl pg_restore psql createdb; do command -v "$binary" >/dev/null; done
[[ $(pg_restore --version) == *" 18."* && $(initdb --version) == *" 18."* ]] || {
  echo 'PostgreSQL 18 server and client required.' >&2; exit 1;
}
# Never inherit connection URLs, SSL keys, service files, passwords, or payment configuration.
for name in $(compgen -v PG); do unset "$name"; done
unset DATABASE_URL ADMIN_DATABASE_URL REDIS_URL BOT_TOKEN TELEGRAM_WEBHOOK_SECRET
# Validate the complete authentic ciphertext before any restore.
age -d -i "$identity" "$archive" >/dev/null 2>/dev/null || { echo 'AURA_RESTORE_DECRYPT_FAILED'; exit 1; }
work=$(mktemp -d /tmp/aura-restore.XXXXXXXX)
export PGHOST="$work/socket" PGPORT=55432 PGUSER=aura_rehearsal PGDATABASE=restore_target PGCONNECT_TIMEOUT=5
mkdir -m 700 "$PGHOST"
cleanup() {
  if [[ -f "$work/data/postmaster.pid" ]]; then
    pg_ctl -D "$work/data" -m immediate -w stop >/dev/null 2>&1 || {
      echo 'AURA_RESTORE_CLEANUP_FAILED: stop isolated cluster before deleting temporary directory' >&2
      return 1
    }
  fi
  rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
# No TCP listeners, separate database cluster, private directory, temporary local role.
initdb -D "$work/data" --username="$PGUSER" --auth-local=trust --auth-host=reject --no-locale >/dev/null 2>&1
pg_ctl -D "$work/data" -l "$work/server.log" -o "-c listen_addresses='' -c unix_socket_directories=$PGHOST -c unix_socket_permissions=0700 -p $PGPORT -c shared_buffers=32MB -c max_connections=5 -c log_statement=none" -w start >/dev/null 2>&1
createdb --maintenance-db=postgres "$PGDATABASE" >/dev/null 2>&1
# No plaintext archive saved. All DB pages remain in the private disposable cluster.
if ! age --decrypt -i "$identity" "$archive" 2>/dev/null | pg_restore --exit-on-error --single-transaction --no-owner --no-acl --dbname="$PGDATABASE" >/dev/null 2>&1; then
  echo 'AURA_RESTORE_FAILED'; exit 1
fi
report=$(psql -X -qAt -v ON_ERROR_STOP=1 -F '|' -f "$root/restore_audit.sql" 2>/dev/null) || {
  echo 'AURA_RESTORE_AUDIT_FAILED'; exit 1;
}
[[ $(printf '%s\n' "$report" | grep -Ec '^(fail|review|info)\|[a-z_]+\|[0-9]+ counts and check names only; no personally identifying records.
if printf '%s\n' "$report" | awk -F'|' '$1=="fail" && $3!=0 {bad=1} END {exit bad?0:1}'; then
  echo 'AURA_RESTORE_INCONSISTENT'
  exit 1
fi
echo 'AURA_RESTORE_OK (review flags still require independent review)'
) == 25 ]] || { echo 'AURA_RESTORE_INCOMPLETE'; exit 1; }
printf '%s\n' "$report"
# Exact counts and check names only; no personally identifying records.
if printf '%s\n' "$report" | awk -F'|' '$1=="fail" && $3!=0 {bad=1} END {exit bad?0:1}'; then
  echo 'AURA_RESTORE_INCONSISTENT'
  exit 1
fi
echo 'AURA_RESTORE_OK (review flags still require independent review)'
