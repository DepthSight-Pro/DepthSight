#!/usr/bin/env bash
set -euo pipefail
umask 077

# Run as an operator with Docker access, from the deployed checkout.
test -s .env
test -f docker-compose.yml
postgres_container=${POSTGRES_CONTAINER:-depthsight_postgres}
backup=$(mktemp -d "$HOME/depthsight-backup-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX")
printf 'Backup directory: %s\n' "$backup"

docker exec "$postgres_container" sh -ec '
    export PGPASSWORD="${POSTGRES_PASSWORD:-}"
    exec pg_dump -w -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc
' > "$backup/db.dump"
docker exec -i "$postgres_container" pg_restore --file=/dev/null < "$backup/db.dump"

paths=(.env docker-compose.yml)
for path in Caddyfile docker-compose.hub.yml docker-compose.bitcart.yml docker-compose.pgbouncer.yml data data_storage L2_data; do
    if [[ -e "$path" ]]; then
        paths+=("$path")
    fi
done
if [[ -f gcp_key.json ]]; then
    paths+=(gcp_key.json)
fi
git rev-parse HEAD > "$backup/REVISION"
tar --exclude='data/startup.log' --exclude='data/migrations.lock' \
    --exclude='data/.update_trigger' --exclude='data/.update_running' \
    -czf "$backup/files.tar.gz" -- "${paths[@]}"
tar -tzf "$backup/files.tar.gz" >/dev/null
(cd "$backup" && sha256sum db.dump files.tar.gz REVISION > SHA256SUMS)
printf 'Verified backup: %s\n' "$backup"
