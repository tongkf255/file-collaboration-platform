#!/usr/bin/env bash
set -euo pipefail
umask 077

# This first-release procedure requires the API to be absent or explicitly stopped.
REPLICAS=$(kubectl get deployment file-platform-api -n file-platform --ignore-not-found -o jsonpath='{.spec.replicas}')
if [[ -n "$REPLICAS" && "$REPLICAS" != "0" ]]; then
  echo "API already running. Stop and use a reviewed maintenance procedure." >&2
  exit 1
fi
kubectl wait --for=condition=Ready pod/mysql-0 -n file-platform --timeout=60s
mkdir -p /root/backups/mysql
BACKUP="/root/backups/mysql/before-identity-$(date +%Y%m%d-%H%M%S)-${RANDOM}.sql.gz"
trap 'rm -f -- "${BACKUP}.partial"' EXIT
kubectl exec -n file-platform mysql-0 -- sh -ec '
  export MYSQL_PWD="$(cat /run/mysql-auth/root-password)"
  exec mysqldump -u root --single-transaction --routines --triggers --events \
    --set-gtid-purged=OFF --no-tablespaces --databases file_platform
' | gzip > "${BACKUP}.partial"
gzip -t "${BACKUP}.partial"
mv "${BACKUP}.partial" "$BACKUP"
sha256sum "$BACKUP" > "${BACKUP}.sha256"
sha256sum -c "${BACKUP}.sha256"
printf 'BACKUP_READY=%s\n' "$BACKUP"
