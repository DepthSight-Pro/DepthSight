"""External smoke test for the Central Hub (no DB access needed).

Validates P0/P1/P2 fixes against a LIVE hub in one run:

  1. Bind new wallet-node via ownership signature        (P0.2)
  2. Replayed bind signature cannot rotate secret        (P0.2)
  3. Telemetry with fresh X-Timestamp accepted           (P2.2)
  4. Resubmit while PENDING still allowed                (P1.2)
  5. Stale X-Timestamp (-10 min) rejected 400            (P2.2)
  6. /mining/status with WRONG secret -> 403             (P0.1)
  7. Revoked node cannot be hijacked by arbitrary secret (P0.1)
  8. Owner re-bind restores access after revoke          (P0.1)

Usage:
    python scripts/hub_smoke.py --hub https://app.depthsight.pro/api/v1/hub
"""

import argparse
import hashlib
import hmac
import json
import sys
import time
import uuid

import httpx
from eth_account import Account
from eth_account.messages import encode_defunct

PURPOSE_BIND = "node-ownership"
PURPOSE_REVOKE = "node-revoke"
TTL = 300


def build_message(address, purpose):
    return (
        "DepthSight Trade Mining - Node Ownership Authorization\n\n"
        f"Wallet Address: {address.lower()}\n"
        f"Purpose: {purpose}\n"
        f"Nonce: {uuid.uuid4().hex}\n"
        f"Expires At: {int(time.time()) + TTL}"
    )


def sign(acct, message):
    sig = acct.sign_message(encode_defunct(text=message))["signature"].hex()
    return sig if sig.startswith("0x") else f"0x{sig}"


def wallet_uuid(address):
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"evm:{address.lower()}"))


class Check:
    results = []

    @classmethod
    def run(cls, name, condition, detail=""):
        status = "PASS" if condition else "FAIL"
        cls.results.append((name, status, detail))
        line = f"[{status}] {name}"
        if detail and not condition:
            line += f"   ({detail})"
        print(line)
        return bool(condition)

    @classmethod
    def skip(cls, name, reason):
        cls.results.append((name, "SKIP", reason))
        print(f"[SKIP] {name}   ({reason})")

    @classmethod
    def summary(cls):
        fails = [r for r in cls.results if r[1] == "FAIL"]
        skipped = [r for r in cls.results if r[1] == "SKIP"]
        passed = len(cls.results) - len(fails) - len(skipped)
        print(
            f"\n=== SMOKE SUMMARY: {passed}/{len(cls.results)} passed"
            + (f", {len(skipped)} skipped ===" if skipped else " ===")
        )
        for name, _, reason in skipped:
            print(f"  SKIPPED: {name} ({reason})")
        for name, _, detail in fails:
            print(f"  FAILED: {name} {detail}")
        return 0 if not fails else 1


def telemetry_body(trade_id, entry=100.0, exit_=101.0, vol=1000.0):
    payload = {
        "symbol": "BTCUSDT",
        "direction": "LONG",
        "entryPrice": entry,
        "exitPrice": exit_,
        "pnlPercent": round((exit_ - entry) / entry * 100, 3),
        "tradeDurationSec": 120,
        "exitReason": "take_profit",
        "tradeMode": "LIVE",
        "strategyBlocks": [{"type": "volume_filter", "params": {"multiplier": 2.0}}],
        "marketContext": {},
        "exchangeId": "weex",
        "marketType": "futures",
        "brokerTradeId": trade_id,
        "tradeVolumeUsdt": vol,
    }
    return json.dumps(payload, sort_keys=True).encode()


def post_report(client, base, node_uuid, secret, body, ts_ms=None):
    sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    headers = {
        "X-Node-UUID": node_uuid,
        "X-Node-Secret": secret,
        "X-Node-Signature": sig,
        "Content-Type": "application/json",
    }
    if ts_ms is not None:
        headers["X-Timestamp"] = str(ts_ms)
    return client.post(f"{base}/telemetry/report", content=body, headers=headers)


def register(client, base, acct, node_uuid, secret, message=None):
    message = message or build_message(acct.address, PURPOSE_BIND)
    return client.post(
        f"{base}/nodes/register",
        json={
            "node_uuid": node_uuid,
            "name": f"SmokeNode-{acct.address[:6]}",
            "node_secret": secret,
            "wallet_address": acct.address,
            "owner_signature": sign(acct, message),
            "owner_message": message,
        },
        timeout=20,
    )


def fetch_report(client, base, node_uuid, secret, broker_id):
    """Fetches one telemetry report of this node by broker_trade_id."""
    r = client.get(
        f"{base}/mining/node-trades",
        params={"search": broker_id, "limit": 5},
        headers={"X-Node-UUID": node_uuid, "X-Node-Secret": secret},
        timeout=15,
    )
    if r.status_code != 200:
        return None
    for item in r.json().get("items", []):
        if item.get("brokerTradeId") == broker_id:
            return item
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hub", required=True)
    args = ap.parse_args()
    base = args.hub.rstrip("/")
    client = httpx.Client(timeout=20)

    acct = Account.create()
    addr = acct.address
    node_uuid = wallet_uuid(addr)
    secret_v1 = "smoke-" + uuid.uuid4().hex[:16]
    secret_v2 = "smoke2-" + uuid.uuid4().hex[:16]

    # 1. Fresh bind
    msg_bind = build_message(addr, PURPOSE_BIND)
    r = register(client, base, acct, node_uuid, secret_v1, msg_bind)
    ok1 = Check.run(
        "1 bind new wallet node -> 201",
        r.status_code == 201,
        f"got {r.status_code} {r.text[:150]}",
    )

    # 2. Replay of the SAME captured signature must not rotate the secret.
    #    Deterministic ECDSA reproduces identical signature bytes.
    if ok1:
        r_replay = client.post(
            f"{base}/nodes/register",
            json={
                "node_uuid": node_uuid,
                "name": "SmokeNode-Replay",
                "node_secret": "attacker-secret-x",
                "wallet_address": addr,
                "owner_signature": sign(acct, msg_bind),
                "owner_message": msg_bind,
            },
            timeout=20,
        )
        Check.run(
            "2 replayed bind signature rejected (secret not rotated)",
            r_replay.status_code != 201,
            f"got {r_replay.status_code}",
        )
        # sanity: original secret must still authorise telemetry
        rb = post_report(
            client,
            base,
            node_uuid,
            secret_v1,
            telemetry_body(f"smoke-sanity-{uuid.uuid4().hex[:8]}"),
            ts_ms=int(time.time() * 1000),
        )
        Check.run(
            "2b original secret still valid after replay attempt",
            rb.status_code == 201,
            f"got {rb.status_code}",
        )

    # 3+4. Telemetry freshness + idempotent resubmit while PENDING
    body = telemetry_body(f"smoke-{uuid.uuid4().hex[:10]}")
    now_ms = int(time.time() * 1000)
    r3 = post_report(client, base, node_uuid, secret_v1, body, ts_ms=now_ms)
    Check.run(
        "3 telemetry fresh X-Timestamp -> 201",
        r3.status_code == 201,
        f"got {r3.status_code}",
    )

    r4 = post_report(
        client, base, node_uuid, secret_v1, body, ts_ms=int(time.time() * 1000)
    )
    Check.run(
        "4 resubmit while PENDING allowed -> 201",
        r4.status_code == 201,
        f"got {r4.status_code}",
    )

    # 5. Stale timestamp
    stale = int(time.time() * 1000) - 10 * 60 * 1000
    r5 = post_report(client, base, node_uuid, secret_v1, body, ts_ms=stale)
    Check.run(
        "5 stale X-Timestamp (-10 min) -> 400",
        r5.status_code == 400,
        f"got {r5.status_code}",
    )

    # 5a/5b. Quality gates (P1): flat and instant trades must NOT be eligible.
    good_bid = json.loads(body)["brokerTradeId"]
    good_item = fetch_report(client, base, node_uuid, secret_v1, good_bid)

    if not good_item or good_item.get("isMiningEligible") is not True:
        Check.skip(
            "5a/5b quality gates",
            "good synthetic trade is not mining-eligible: check that global "
            "mining is enabled and 'weex' (+futures) is in eligible_exchanges",
        )
    else:
        flat = telemetry_body(
            f"smoke-flat-{uuid.uuid4().hex[:8]}", entry=100.0, exit_=100.01
        )  # movement 0.01% < default 0.15%
        rf = post_report(
            client, base, node_uuid, secret_v1, flat, ts_ms=int(time.time() * 1000)
        )
        flat_item = (
            fetch_report(
                client, base, node_uuid, secret_v1, json.loads(flat)["brokerTradeId"]
            )
            if rf.status_code == 201
            else None
        )
        Check.run(
            "5a FLAT trade (< min price movement) not eligible",
            bool(flat_item) and flat_item.get("isMiningEligible") is False,
            f"posted={rf.status_code} item={flat_item}",
        )

        instant_payload = json.loads(
            telemetry_body(f"smoke-fast-{uuid.uuid4().hex[:8]}", exit_=101.0)
        )
        instant_payload["tradeDurationSec"] = 10  # < min_trade_duration_sec (30)
        instant = json.dumps(instant_payload, sort_keys=True).encode()
        ri = post_report(
            client, base, node_uuid, secret_v1, instant, ts_ms=int(time.time() * 1000)
        )
        inst_item = (
            fetch_report(
                client, base, node_uuid, secret_v1, instant_payload["brokerTradeId"]
            )
            if ri.status_code == 201
            else None
        )
        Check.run(
            "5b INSTANT trade (< min hold time) not eligible",
            bool(inst_item) and inst_item.get("isMiningEligible") is False,
            f"posted={ri.status_code} item={inst_item}",
        )

    # 6. Wrong secret on status endpoint must NOT be adopted
    r6 = client.get(
        f"{base}/mining/status",
        headers={"X-Node-UUID": node_uuid, "X-Node-Secret": "wrong-guess"},
        timeout=15,
    )
    Check.run(
        "6 wrong secret on /mining/status -> 403",
        r6.status_code == 403,
        f"got {r6.status_code}",
    )

    # 7. Revoke then try hijack
    msg_rev = build_message(addr, PURPOSE_REVOKE)
    r_rev = client.post(
        f"{base}/nodes/revoke-telemetry",
        json={
            "node_uuid": node_uuid,
            "owner_signature": sign(acct, msg_rev),
            "owner_message": msg_rev,
        },
        timeout=15,
    )
    Check.run(
        "7a revoke with REVOKE-signature -> 200",
        r_rev.status_code == 200,
        f"got {r_rev.status_code}",
    )

    r_hijack = client.get(
        f"{base}/mining/status",
        headers={"X-Node-UUID": node_uuid, "X-Node-Secret": "hijacker-secret"},
        timeout=15,
    )
    Check.run(
        "7b revoked node NOT adoptable by arbitrary secret -> 403",
        r_hijack.status_code == 403,
        f"got {r_hijack.status_code}",
    )

    # 8. Owner recovery via fresh bind
    r_fix = register(client, base, acct, node_uuid, secret_v2)
    Check.run(
        "8 owner re-bind after revoke -> 2xx",
        r_fix.status_code in (200, 201),
        f"got {r_fix.status_code}",
    )
    r_ok = client.get(
        f"{base}/mining/status",
        headers={"X-Node-UUID": node_uuid, "X-Node-Secret": secret_v2},
        timeout=15,
    )
    Check.run(
        "8b new secret works on /mining/status -> 200",
        r_ok.status_code == 200,
        f"got {r_ok.status_code}",
    )

    sys.exit(Check.summary())


if __name__ == "__main__":
    main()
