#!/usr/bin/env bash
# Exercises the release script without invoking Docker or contacting any service.
set -euo pipefail

release_script=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../infra/aws" && pwd -P)/hub_release.sh
workspace=$(mktemp -d -t depthsight-release-audit.XXXXXX)
trap '[[ $workspace = /*/depthsight-release-audit.* ]] && rm -rf -- "$workspace"' EXIT
mkdir -p "$workspace"/{repo,output,tools}

cat > "$workspace/tools/docker" <<'DOCKER'
#!/usr/bin/env bash
set -euo pipefail
case "$*" in
    "compose "*" config --environment")
        printf 'PUBLIC_BASE_URL=https://%s.example.test\n' "${PUBLIC_FIXTURE:-first}"
        printf 'VITE_GOOGLE_CLIENT_ID=browser-synthetic\nAWS_SECRET_ACCESS_KEY=synthetic-marker\n'
        ;;
    "compose "*)
        test -f hub_private/tasks.py
        test ! -e hub_private/tests
        test ! -e hub_private/local.env
        grep -qx 'VITE_GOOGLE_CLIENT_ID=browser-synthetic' .env
        ! grep -q 'synthetic-marker' .env
        ;;
    "image inspect "*) printf 'linux/amd64\n' ;;
    "image save -o "*) printf 'synthetic image\n' > "$4" ;;
    "image save "*) printf 'synthetic image\n' ;;
    *) exit 3 ;;
esac
DOCKER
chmod +x "$workspace/tools/docker"
export PATH="$workspace/tools:$PATH"

cd "$workspace/repo"
git init -q
mkdir -p infra/aws hub_private/tests
printf 'services: {}\n' > docker-compose.hub.yml
printf 'services: {}\n' > docker-compose.trading-worker.yml
printf 'echo synthetic\n' > infra/aws/trading_worker_bootstrap.sh
git add docker-compose.hub.yml docker-compose.trading-worker.yml infra/aws/trading_worker_bootstrap.sh
git -c core.hooksPath=/dev/null -c user.email=audit@example.test -c user.name=Audit commit -qm 'Synthetic release tree'
printf '# first closed layer\n' > hub_private/tasks.py
printf 'synthetic test marker\n' > hub_private/tests/never-published.py
printf 'synthetic private marker\n' > hub_private/local.env

bash "$release_script" build "$workspace/output"
printf '# second closed layer\n' > hub_private/tasks.py
bash "$release_script" build "$workspace/output"
PUBLIC_FIXTURE=second bash "$release_script" build "$workspace/output"
bash "$release_script" build "$workspace/output"

shopt -s nullglob
manifests=("$workspace"/output/*.manifest)
test "${#manifests[@]}" -eq 3
test "$(awk '/^core / {print $2}' "${manifests[@]}" | sort -u | wc -l)" -eq 1
test "$(awk '/^private / {print $2}' "${manifests[@]}" | sort -u | wc -l)" -eq 2
test "$(awk '/^public-config / {print $2}' "${manifests[@]}" | sort -u | wc -l)" -eq 2
! grep -q 'synthetic-marker' "${manifests[@]}"

tag=${manifests[0]##*depthsight-hub-}
HUB_IMAGE_RELEASE=${tag%.tar.gz.manifest} bash "$release_script" trading-build "$workspace/output"
printf 'Release manifest regression passed with stub Docker\n'
