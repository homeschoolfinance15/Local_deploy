#!/bin/sh
# Daily Postgres backup for the Command Center (run by the `backup` service in compose.yml).
set -u
# Dumps hold TOTP secrets and not-yet-installed boxes' secrets: owner-only files.
umask 077
while true; do
  day=$(date +%F)
  if pg_dump -h postgres -U cc -Fc cc > "/backups/cc-$day.dump.tmp"; then
    mv "/backups/cc-$day.dump.tmp" "/backups/cc-$day.dump"
  else
    echo "backup failed" >&2
  fi
  # Prune old dumps.
  find /backups -name 'cc-*.dump' -mtime +"${KEEP_DAYS:-14}" -exec rm -f {} +
  sleep 86400
done
