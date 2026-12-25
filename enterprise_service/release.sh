#!/usr/bin/env bash
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"
compose=(docker compose -p "${ENTERPRISE_PROJECT:-depthsight-enterprise}" -f enterprise_service/compose.yml)

case "${1:-}" in
    build)
        : "${ENTERPRISE_IMAGE:?Set a local Enterprise image tag}"
        docker build -f enterprise_service/Dockerfile -t "$ENTERPRISE_IMAGE" .
        ;;
    plan)
        "${compose[@]}" config --quiet
        "${compose[@]}" config --images
        printf 'Persistent volume %s\n' "$ENTERPRISE_VOLUME"
        ;;
    apply|rollback)
        [[ "${2:-}" == --apply && $# == 2 ]]
        "${compose[@]}" config --quiet
        docker image inspect "$ENTERPRISE_IMAGE" >/dev/null
        previous=$("${compose[@]}" ps -a -q enterprise)
        if [[ -n "$previous" ]]; then
            volume=$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/app/state"}}{{.Name}}{{end}}{{end}}' "$previous")
            [[ "$volume" == "$ENTERPRISE_VOLUME" ]] || {
                printf 'The running deployment uses a different resource journal volume.\n' >&2
                exit 1
            }
        fi
        "${compose[@]}" up -d --no-build --pull never --wait
        ;;
    status)
        "${compose[@]}" ps
        ;;
    backup)
        target="${2:?Specify a new local backup path}"
        umask 077
        tmp=$(mktemp -- "$target.XXXXXX")
        trap 'rm -f -- "$tmp"' EXIT
        "${compose[@]}" exec -T enterprise python -c '
import os
import shutil
import sqlite3
import sys
import tempfile
with tempfile.TemporaryDirectory() as tmp:
    source = sqlite3.connect("file:" + os.environ["ENTERPRISE_STATE_PATH"] + "?mode=ro", uri=True)
    target = os.path.join(tmp, "backup.sqlite3")
    with sqlite3.connect(target) as backup:
        source.backup(backup)
        if backup.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise RuntimeError("Enterprise backup integrity check failed")
    with open(target, "rb") as stream:
        shutil.copyfileobj(stream, sys.stdout.buffer)
' > "$tmp"
        ln -- "$tmp" "$target"
        ;;
    restore)
        [[ $# == 3 && "$3" == --restore-empty && -f "$2" ]]
        [[ -z "$("${compose[@]}" ps -a -q enterprise)" ]] || {
            printf 'Restore requires an isolated project with no existing Enterprise container.\n' >&2
            exit 1
        }
        "${compose[@]}" run --rm -T --no-deps --pull never --entrypoint python enterprise -c '
import os
import sqlite3
import sys
import tempfile
target = os.environ["ENTERPRISE_STATE_PATH"]
with tempfile.NamedTemporaryFile(dir=os.path.dirname(target)) as incoming:
    while data := sys.stdin.buffer.read(1024 * 1024):
        incoming.write(data)
    incoming.flush()
    with sqlite3.connect("file:" + incoming.name + "?mode=ro", uri=True) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise RuntimeError("Backup integrity check failed")
        if db.execute("SELECT name FROM identity WHERE slot=1").fetchone() != (os.environ["HUB_ENTERPRISE_DEPLOYMENT"],):
            raise RuntimeError("Backup belongs to a different deployment")
    os.link(incoming.name, target)
' < "$2"
        ;;
    *)
        printf 'Usage: %s build | plan | apply --apply | rollback --apply | status | backup FILE | restore FILE --restore-empty\n' "$0" >&2
        exit 2
        ;;
esac
