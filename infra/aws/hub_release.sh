#!/usr/bin/env bash
set -euo pipefail
umask 077

case "${1:-}" in
    build)
        [[ $# == 2 && -f hub_private/tasks.py && -f docker-compose.hub.yml ]]
        output_directory=$(cd -- "$2" && pwd -P)
        checkout=$(pwd -P)
        case "$output_directory/" in
            "$checkout/"*) echo 'Store the private Hub bundle outside the checkout.' >&2; exit 1 ;;
        esac
        revision=$(git rev-parse HEAD)
        if [[ -n "$(git status --porcelain --untracked-files=all -- ':!hub_private')" ]]; then
            echo 'Build from a clean, reviewed Hub revision.' >&2
            exit 1
        fi
        staging=$(mktemp -d)
        temporary=
        trap 'if [[ -n "$temporary" ]]; then rm -f -- "$temporary"; fi; rm -rf -- "$staging"' EXIT
        git archive "$revision" | tar -x -C "$staging"
        mkdir -p "$staging/hub_private"
        for source in hub_private/*.py; do
            [[ -f "$source" && ! -L "$source" ]]
            install -m 0644 -- "$source" "$staging/$source"
        done
        private_manifest=$(cd "$staging" && LC_ALL=C sha256sum hub_private/*.py | LC_ALL=C sort)
        private_digest=$(printf '%s\n' "$private_manifest" | sha256sum | cut -d ' ' -f 1)
        # Compose resolves the existing public browser build inputs, including .env
        # interpolation. Keep the actual .env outside the Docker build context.
        public_inputs=$(docker compose -f docker-compose.yml -f docker-compose.hub.yml config --environment \
            | LC_ALL=C awk '/^(PUBLIC_BASE_URL|VITE_GOOGLE_CLIENT_ID)=/' | LC_ALL=C sort)
        public_digest=$(printf '%s\n' "$public_inputs" | sha256sum | cut -d ' ' -f 1)
        build_manifest=$(printf 'core %s\nprivate %s\npublic-config %s\n%s\n' \
            "$revision" "$private_digest" "$public_digest" "$private_manifest")
        build_digest=$(printf '%s\n' "$build_manifest" | sha256sum | cut -d ' ' -f 1)
        release="$revision-$build_digest"
        archive="$output_directory/depthsight-hub-$release.tar.gz"
        if [[ -f "$archive" && -f "$archive.sha256" && -f "$archive.manifest" ]]; then
            [[ "$(<"$archive.manifest")" == "$build_manifest" ]]
            (cd "$output_directory" && sha256sum --strict --check "$(basename "$archive.sha256")")
            exit
        fi
        [[ ! -e "$archive" && ! -e "$archive.sha256" && ! -e "$archive.manifest" ]]
        temporary=$(mktemp -- "$output_directory/.depthsight-images-XXXXXX")
        export DOCKER_DEFAULT_PLATFORM=linux/amd64 HUB_IMAGE_RELEASE="$release"
        printf '%s\n' "$public_inputs" > "$staging/.env"
        (cd "$staging" && docker compose -f docker-compose.yml -f docker-compose.hub.yml \
            --profile cloud-compute build migrate compute-control frontend pwa)
        docker image save "depthsight-backend:$release" "depthsight-frontend:$release" \
            "depthsight-pwa:$release" "depthsight-compute-control:$release" | gzip -c > "$temporary"
        mv -- "$temporary" "$archive"
        (cd "$output_directory" && sha256sum "$(basename "$archive")") > "$archive.sha256"
        printf '%s\n' "$build_manifest" > "$archive.manifest"
        printf 'Private Hub bundle saved to %s\n' "$archive"
        ;;
    load)
        [[ $# == 3 && $3 =~ ^[a-f0-9]{64}$ ]]
        actual=$(sha256sum -- "$2" | cut -d ' ' -f 1)
        [[ "$actual" == "$3" ]] || { echo 'Hub bundle checksum mismatch.' >&2; exit 1; }
        docker image load -i "$2"
        ;;
    trading-build)
        [[ $# == 2 ]]
        output_directory=$(cd -- "$2" && pwd -P)
        checkout=$(pwd -P)
        case "$output_directory/" in
            "$checkout/"*) echo 'Store the private trading bundle outside the checkout.' >&2; exit 1 ;;
        esac
        revision=$(git rev-parse HEAD)
        release=${HUB_IMAGE_RELEASE:?Select the reviewed private Hub image tag}
        [[ "$release" =~ ^[a-f0-9]{40}(-[a-f0-9]{64})?$ && "$release" = "$revision"* ]]
        archive="$output_directory/depthsight-trading-$release.tar.gz"
        if [[ -f "$archive" && -f "$archive.sha256" ]]; then
            (cd "$output_directory" && sha256sum --strict --check "$(basename "$archive.sha256")")
            exit
        fi
        [[ ! -e "$archive" && ! -e "$archive.sha256" ]]
        [[ "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "depthsight-backend:$release")" == linux/amd64 ]]
        staging=$(mktemp -d -- "$output_directory/.depthsight-trading-XXXXXX")
        trap 'rm -f -- "$staging/worker.tar" "$staging/release" "$staging/bootstrap.sh" "$staging/compose.yml" "$staging/bundle"; rmdir -- "$staging"' EXIT
        docker image save -o "$staging/worker.tar" "depthsight-backend:$release"
        git show "$revision:infra/aws/trading_worker_bootstrap.sh" > "$staging/bootstrap.sh"
        git show "$revision:docker-compose.trading-worker.yml" > "$staging/compose.yml"
        printf '%s\n' "$release" > "$staging/release"
        tar -czf "$staging/bundle" -C "$staging" release bootstrap.sh compose.yml worker.tar
        mv -- "$staging/bundle" "$archive"
        (cd "$output_directory" && sha256sum "$(basename "$archive")") > "$archive.sha256"
        ;;
    trading-load)
        [[ $# == 3 && $EUID == 0 && $3 =~ ^[a-f0-9]{64}$ ]]
        destination=/opt/depthsight
        [[ ! -e "$destination/.trading-worker.env" && ! -e "$destination/.env" ]]
        [[ "$(sha256sum -- "$2" | cut -d ' ' -f 1)" == "$3" ]]
        release=$(tar -xOzf "$2" release)
        [[ "$release" =~ ^[a-f0-9]{40}(-[a-f0-9]{64})?$ ]]
        tar -xOzf "$2" worker.tar | docker image load
        [[ "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "depthsight-backend:$release")" == linux/amd64 ]]
        staging=$(mktemp -d)
        trap 'rm -f -- "$staging/bootstrap.sh" "$staging/compose.yml"; rmdir -- "$staging"' EXIT
        tar -xOzf "$2" bootstrap.sh > "$staging/bootstrap.sh"
        tar -xOzf "$2" compose.yml > "$staging/compose.yml"
        install -d -m 0755 "$destination/infra/aws"
        install -m 0755 "$staging/bootstrap.sh" "$destination/infra/aws/trading_worker_bootstrap.sh"
        install -m 0644 "$staging/compose.yml" "$destination/docker-compose.trading-worker.yml"
        printf 'Trading AMI contents staged for %s\n' "$release"
        ;;
    *)
        printf 'Usage: %s {build|trading-build} OUTPUT_DIR | {load|trading-load} ARCHIVE EXPECTED_SHA256\n' "$0" >&2
        exit 2
        ;;
esac
