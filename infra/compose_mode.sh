#!/bin/bash

# Called from the project directory by deploy.sh and update.sh.
deployment_mode() {
    local mode="${DEPTHSIGHT_DEPLOYMENT:-}"
    if [ -z "$mode" ] && [ -f .env ]; then
        mode="$(sed -nE 's/^DEPTHSIGHT_DEPLOYMENT=([a-z-]+)[[:space:]]*$/\1/p' .env | tail -n 1)"
    fi
    printf '%s\n' "${mode:-self-hosted}"
}

hub_compute_profile() {
    case "$1" in
        local) printf '%s\n' compute ;;
        fargate) printf '%s\n' cloud-compute ;;
        *) echo 'Choose HUB_COMPUTE_MODE=local or HUB_COMPUTE_MODE=fargate.' >&2; return 1 ;;
    esac
}

deploy_aws_hub() {
    if [ ! -f .env ] || [ ! -f docker-compose.hub.yml ] || [ ! -f hub_private/tasks.py ]; then
        echo 'AWS Cloud requires a prepared Hub checkout, .env and the private broker module.' >&2
        return 1
    fi
    if [ "$(DEPTHSIGHT_DEPLOYMENT= deployment_mode)" != aws-cloud ]; then
        echo 'Set DEPTHSIGHT_DEPLOYMENT=aws-cloud in .env before deploying the Hub.' >&2
        return 1
    fi
    local compute_mode compute_profile previous_compute
    compute_mode="$(sed -nE 's/^HUB_COMPUTE_MODE=([^[:space:]]+)[[:space:]]*$/\1/p' .env | tail -n 1)"
    compute_profile="$(hub_compute_profile "$compute_mode")" || return
    local trading_scale="${HUB_TRADING_AUTOSCALE:-$(sed -nE 's/^HUB_TRADING_AUTOSCALE=([^[:space:]]+)[[:space:]]*$/\1/p' .env | tail -n 1)}"
    if [ "${trading_scale:-false}" != false ] && [ "$trading_scale" != true ]; then
        echo 'Set HUB_TRADING_AUTOSCALE to true or false.' >&2
        return 1
    fi
    docker info --format '{{.ServerVersion}}' >/dev/null || return
    if [ "$(docker inspect --format '{{.State.Running}}' depthsight_bot 2>/dev/null)" = true ] &&
        [ "${HUB_LIVE_MAINTENANCE:-}" != exchange-reconciled ]; then
        echo 'A trading process is running. Reconcile the exchange and hand off its obligations before maintenance.' >&2
        return 1
    fi

    local -a compose=(docker compose -f docker-compose.yml -f docker-compose.hub.yml --profile "$compute_profile")
    local live="${HUB_DEPLOY_LIVE:-$(sed -nE 's/^HUB_DEPLOY_LIVE=(true|false)[[:space:]]*$/\1/p' .env | tail -n 1)}"
    if [ "$trading_scale" = true ]; then
        if [ "$live" != true ] || [ ! -f .trading-controller.env ] || \
            ! grep -Eq '^HUB_TRADING_EC2_CANARY=enabled-mainnet[[:space:]]*$' .env || \
            ! grep -Eq '^HUB_TRADING_MAINNET_FLEET_ACCEPTED=[a-z_,]+[[:space:]]*$' .env; then
            echo 'Mainnet autoscale requires an accepted exchange fleet and a configured live Hub.' >&2
            return 1
        fi
        compose+=(-f docker-compose.trading-control.yml --profile trading-canary)
    fi
    local private_ip worker_cidr
    private_ip="$(sed -nE 's/^HUB_WORKER_PRIVATE_IP=([0-9.]+)[[:space:]]*$/\1/p' .env | tail -n 1)"
    worker_cidr="$(sed -nE 's/^HUB_WORKER_SUBNET_CIDR=([0-9./]+)[[:space:]]*$/\1/p' .env | tail -n 1)"
    if [ -n "$private_ip" ] || [ -n "$worker_cidr" ]; then
        if [ -z "$private_ip" ] || [ -z "$worker_cidr" ]; then
            echo 'Configure both HUB_WORKER_PRIVATE_IP and HUB_WORKER_SUBNET_CIDR.' >&2
            return 1
        fi
        # Install the pre-DNAT rule before Compose publishes any port.
        bash infra/aws/private_network.sh "$private_ip" "$worker_cidr" || return
        export HUB_WORKER_PRIVATE_IP="$private_ip"
        compose+=(-f docker-compose.aws-network.yml)
    fi
    # The live worker remains opt-in after the Hub has been measured.
    if [ "$live" = true ]; then
        install -d -o 1000 -g 1000 -m 0700 /var/lib/depthsight-runtime || return
        compose+=(--profile live)
    fi
    export COMPOSE_PROFILES= HUB_COMPUTE_MODE="$compute_mode"
    "${compose[@]}" config --quiet || return
    mkdir -p data data_storage logs || return
    chown 1000:1000 data data_storage logs || return
    if [ ! -e gcp_key.json ]; then
        (umask 077 && touch gcp_key.json) || return
    fi
    if [ ! -f gcp_key.json ]; then
        echo 'gcp_key.json must be a regular file.' >&2
        return 1
    fi
    local build_option=--build
    if [ "${HUB_PREBUILT_IMAGES:-$(sed -nE 's/^HUB_PREBUILT_IMAGES=(true|false)[[:space:]]*$/\1/p' .env | tail -n 1)}" = true ]; then
        local release image
        release="${HUB_IMAGE_RELEASE:-$(sed -nE 's/^HUB_IMAGE_RELEASE=([a-f0-9]{40}(-[a-f0-9]{64})?)[[:space:]]*$/\1/p' .env | tail -n 1)}"
        if [[ ! "$release" =~ ^[a-f0-9]{40}(-[a-f0-9]{64})?$ ]]; then
            echo 'Set HUB_IMAGE_RELEASE to the reviewed prebuilt image tag.' >&2
            return 1
        fi
        export HUB_IMAGE_RELEASE="$release"
        local -a images=(backend frontend pwa)
        if [ "$compute_mode" = fargate ]; then
            images+=(compute-control)
        fi
        for image in "${images[@]}"; do
            docker image inspect "depthsight-$image:$release" >/dev/null || return
        done
        build_option=--no-build
    fi
    "${compose[@]}" up -d --wait --no-deps postgres || return
    local postgres_container project previous_container
    postgres_container="$("${compose[@]}" ps -q postgres)" || return
    project="$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$postgres_container")" || return
    [ -n "$project" ] || return 1
    if [ "$compute_mode" = fargate ]; then
        previous_compute=compute
    else
        previous_compute=compute-control
    fi
    previous_container="$(docker ps -q --filter "label=com.docker.compose.project=$project" \
        --filter "label=com.docker.compose.service=$previous_compute")" || return
    if [ -n "$previous_container" ]; then
        echo 'Drain the previous research backend before switching Hub compute mode.' >&2
        return 1
    fi
    if [ "$trading_scale" != true ]; then
        local coordinator
        coordinator="$(docker ps -q --filter "label=com.docker.compose.project=$project" \
            --filter label=com.docker.compose.service=trading-control)" || return
        if [ -n "$coordinator" ] && [ "$(docker inspect --format \
            '{{range .Config.Env}}{{if eq . "HUB_TRADING_AUTOSCALE=true"}}true{{end}}{{end}}' \
            "$coordinator")" = true ]; then
            docker stop "$coordinator" >/dev/null || return
        fi
    fi
    if [ "$build_option" = --build ]; then
        "${compose[@]}" build migrate || return
    fi
    "${compose[@]}" run --rm --no-deps migrate || return
    if [ "$compute_mode" = fargate ]; then
        bash infra/aws/hub_host.sh configure-dispatcher || return
    fi
    "${compose[@]}" up -d "$build_option" && "${compose[@]}" ps
}
