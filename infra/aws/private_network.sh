#!/usr/bin/env bash
set -euo pipefail

ip=$1
subnet=$2
rules=$(mktemp)
trap 'rm -f -- "$rules"' EXIT

python3 - "$ip" "$subnet" >"$rules" <<'PY'
from ipaddress import IPv4Address, IPv4Network
import sys

ip = IPv4Address(sys.argv[1])
network = IPv4Network(sys.argv[2])
private = [IPv4Network(block) for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
if (
    not any(ip in block for block in private)
    or not any(network.subnet_of(block) for block in private)
    or network.prefixlen < 20
    or ip in network
):
    raise SystemExit("Use the Lightsail private IPv4 and a separate dedicated VPC subnet (/20 or narrower).")

print("add table ip depthsight_worker_ingress")
print("flush table ip depthsight_worker_ingress")
print("add chain ip depthsight_worker_ingress inbound { type filter hook prerouting priority -150; policy accept; }")
print(f"add rule ip depthsight_worker_ingress inbound ip daddr {ip} tcp dport {{ 5432, 6379 }} ip saddr != {network} drop")
PY

nft --check --file "$rules"
install -d -m 0755 /etc/depthsight /etc/systemd/system/docker.service.d
install -m 0600 "$rules" /etc/depthsight/worker-ingress.nft
cat >/etc/systemd/system/docker.service.d/30-depthsight-network.conf <<'UNIT'
[Service]
ExecStartPre=/usr/sbin/nft --file /etc/depthsight/worker-ingress.nft
UNIT
systemctl daemon-reload
nft --file /etc/depthsight/worker-ingress.nft
