#!/usr/bin/env bash
set -euo pipefail

# A fresh target with only its Postgres container running. Pass the exact
# target container explicitly so an accidental default cannot select a writer.
if [[ $# != 2 || ${HUB_RESTORE_CONFIRM:-} != empty-target ]]; then
    printf 'Usage: HUB_RESTORE_CONFIRM=empty-target bash %s BACKUP_DIR TARGET_CONTAINER\n' "$0" >&2
    exit 2
fi
backup=$(cd -- "$1" && pwd)
postgres_container=$2
(cd "$backup" && sha256sum --strict --check SHA256SUMS)

objects=$(docker exec "$postgres_container" sh -ec '
    export PGPASSWORD="${POSTGRES_PASSWORD:-}"
    exec psql -X -w -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -v ON_ERROR_STOP=1 -c "$1"
' sh "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema'")
if [[ "$objects" != 0 ]]; then
    printf 'Restore refused: target database already has user objects.\n' >&2
    exit 1
fi

docker exec -i "$postgres_container" sh -ec '
    export PGPASSWORD="${POSTGRES_PASSWORD:-}"
    exec pg_restore -w -U "$POSTGRES_USER" -d "$POSTGRES_DB" --exit-on-error --single-transaction
' < "$backup/db.dump"
