#!/usr/bin/env bash
set -euo pipefail
umask 077
cd /opt/depthsight

region=$1
stack=$2
runtime=${3:-testnet}
[[ "$runtime" = testnet || "$runtime" = mainnet ]]
token=$(curl --noproxy '*' --silent --show-error --fail --max-time 4 \
    -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' \
    http://169.254.169.254/latest/api/token)
worker=$(curl --noproxy '*' --silent --show-error --fail --max-time 4 \
    -H "X-aws-ec2-metadata-token: $token" \
    http://169.254.169.254/latest/meta-data/instance-id)
[[ "$worker" =~ ^i-[0-9a-f]{8,17}$ ]]
tmp=$(mktemp -- .trading-worker-XXXXXX)
trap 'rm -f -- "$tmp"' EXIT
aws --region "$region" --no-cli-pager ssm get-parameter --with-decryption \
    --name "/depthsight/$stack/trading/$runtime-env" --query 'Parameter.Value' --output text > "$tmp"
grep -Eq "^ACTIVE_TRADING_ENVIRONMENT=$runtime[[:space:]]*$" "$tmp"
if [ "$runtime" = testnet ]; then
    ownership=$(sed -nE 's/^HUB_TRADING_OWNERSHIP=((binance|cex)-testnet)[[:space:]]*$/\1/p' "$tmp")
    if grep -q '^HUB_TRADING_OWNERSHIP=' "$tmp"; then
        [[ "$ownership" =~ ^(binance|cex)-testnet$ ]]
    else
        ownership=binance-testnet
    fi
    grep -Eq '^HUB_TRADING_TESTNET_KEYS=[0-9,]+[[:space:]]*$' "$tmp"
    if [ "$ownership" = cex-testnet ]; then
        grep -Eq '^HUB_TRADING_AUTOSCALE=false[[:space:]]*$' "$tmp"
        grep -Eq '^HUB_TRADING_EC2_CANARY=enabled-testnet[[:space:]]*$' "$tmp"
    fi
else
    ownership=$(sed -nE 's/^HUB_TRADING_OWNERSHIP=(mainnet|(binance|bybit|okx|bitget|weex|hyperliquid)-mainnet)[[:space:]]*$/\1/p' "$tmp")
    [[ "$ownership" =~ ^(mainnet|(binance|bybit|okx|bitget|weex|hyperliquid)-mainnet)$ ]]
    grep -Eq '^HUB_TRADING_MANAGED_KEYS=[0-9,]+[[:space:]]*$' "$tmp"
    grep -Eq '^HUB_TRADING_AUTOSCALE=true[[:space:]]*$' "$tmp"
    grep -Eq '^HUB_TRADING_EC2_CANARY=enabled-mainnet[[:space:]]*$' "$tmp"
    grep -Eq '^HUB_TRADING_MAINNET_GATE=exchange-and-handoff-accepted[[:space:]]*$' "$tmp"
    grep -Eq '^HUB_TRADING_MAINNET_FLEET_ACCEPTED=[a-z_,]+[[:space:]]*$' "$tmp"
fi
release=$(sed -nE 's/^HUB_IMAGE_RELEASE=([a-f0-9]{40}(-[a-f0-9]{64})?)[[:space:]]*$/\1/p' "$tmp" | tail -n 1)
[[ "$release" =~ ^[a-f0-9]{40}(-[a-f0-9]{64})?$ ]]
docker image inspect "depthsight-backend:$release" >/dev/null
mv -- "$tmp" .trading-worker.env
export HUB_IMAGE_RELEASE="$release" HUB_TRADING_WORKER="$worker"
export HUB_EC2_TRADING_ENVIRONMENT="$runtime" HUB_EC2_TRADING_OWNERSHIP="$ownership"
install -d -o 1000 -g 1000 -m 0700 /var/lib/depthsight-runtime
docker compose --env-file .trading-worker.env -f docker-compose.trading-worker.yml up -d --no-build
