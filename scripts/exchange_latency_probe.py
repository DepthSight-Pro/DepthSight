"""Measure public market-data endpoints without exchange credentials."""

import argparse
import asyncio
import json
import math
from socket import AF_INET
import subprocess
from time import perf_counter


# Values are fixed to public market-data endpoints. The Hyperliquid POST is a
# read-only info query, with neither an address nor order data in its body.
EXCHANGES = {
    "binance": (
        "https://fapi.binance.com/fapi/v1/time",
        "serverTime",
        "wss://fstream.binance.com/market/ws/btcusdt@aggTrade",
        None,
        "e",
        "aggTrade",
    ),
    "bybit": (
        "https://api.bybit.com/v5/market/time",
        "time",
        "wss://stream.bybit.com/v5/public/linear",
        {"op": "subscribe", "args": ["publicTrade.BTCUSDT"]},
        "topic",
        "publicTrade.BTCUSDT",
    ),
    "okx": (
        "https://openapi.okx.com/api/v5/public/time",
        "data",
        "wss://ws.okx.com/ws/v5/public",
        {"op": "subscribe", "args": [{"channel": "trades", "instId": "BTC-USDT-SWAP"}]},
        "arg",
        {"channel": "trades", "instId": "BTC-USDT-SWAP"},
    ),
    "bitget": (
        "https://api.bitget.com/api/v2/public/time",
        "data",
        "wss://ws.bitget.com/v2/ws/public",
        {
            "op": "subscribe",
            "args": [
                {"instType": "USDT-FUTURES", "channel": "trade", "instId": "BTCUSDT"}
            ],
        },
        "arg",
        {"instType": "USDT-FUTURES", "channel": "trade", "instId": "BTCUSDT"},
    ),
    "weex": (
        "https://api-contract.weex.com/capi/v3/market/time",
        "serverTime",
        "wss://ws-contract.weex.com/v3/ws/public",
        {"method": "SUBSCRIBE", "params": ["BTCUSDT@trade"], "id": 1},
        "e",
        "trade",
    ),
    "hyperliquid": (
        "https://api.hyperliquid.xyz/info",
        "BTC",
        "wss://api.hyperliquid.xyz/ws",
        {"method": "subscribe", "subscription": {"type": "trades", "coin": "BTC"}},
        "channel",
        "trades",
    ),
}
TIMINGS = ("namelookup", "connect", "appconnect", "starttransfer", "total")


def rest_sample(exchange, url, expected):
    command = [
        "curl",
        "-q",
        "--noproxy",
        "*",
        "--proto",
        "=https",
        "-4",
        "-sS",
        "--max-time",
        "8",
        "--max-filesize",
        "1048576",
        "--write-out",
        "\n%{http_code} %{remote_ip} "
        + " ".join(f"%{{time_{key}}}" for key in TIMINGS),
    ]
    if exchange == "hyperliquid":
        command += [
            "--header",
            "Content-Type: application/json",
            "--data",
            '{"type":"allMids"}',
        ]
    reply = subprocess.run([*command, url], capture_output=True, text=True, timeout=10)
    if reply.returncode:
        return {"error": f"curl_exit_{reply.returncode}"}
    body, metrics = reply.stdout.rsplit("\n", 1)
    status, ip, dns, tcp, tls, first_byte, total = metrics.split()
    if status != "200":
        return {"error": f"http_{status}", "remote_ip": ip}
    payload = json.loads(body)
    if (
        not isinstance(payload, dict)
        or expected not in payload
        or ("code" in payload and payload["code"] not in {0, "0", "00000"})
        or payload.get("retCode", 0) != 0
    ):
        return {"error": "unexpected_market_response", "remote_ip": ip}
    dns, tcp, tls, first_byte, total = map(float, (dns, tcp, tls, first_byte, total))
    return {
        "remote_ip": ip,
        "dns_ms": dns * 1000,
        "tcp_ms": (tcp - dns) * 1000,
        "tls_ms": (tls - tcp) * 1000,
        "first_byte_ms": first_byte * 1000,
        "total_ms": total * 1000,
    }


async def websocket_sample(url, subscription, field, expected):
    from websockets.asyncio.client import connect
    from websockets.exceptions import InvalidStatus, WebSocketException

    start = perf_counter()
    try:
        async with (
            asyncio.timeout(12),
            connect(
                url,
                family=AF_INET,
                open_timeout=8,
                close_timeout=1,
                ping_interval=None,
                max_size=1024**2,
            ) as ws,
        ):
            ready = perf_counter()
            if subscription:
                await ws.send(json.dumps(subscription))
            while True:
                message = json.loads(await ws.recv())
                if not isinstance(message, dict):
                    continue
                if message.get("event") == "error" or message.get("success") is False:
                    return {"error": "subscription_rejected"}
                if message.get(field) == expected and (
                    field == "e" or message.get("data")
                ):
                    break
            first_trade_ms = (perf_counter() - ready) * 1000
            # The control-frame Pong measures network/application RTT independently of trade frequency.
            result = {
                "remote_ip": ws.remote_address[0],
                "handshake_ms": (ready - start) * 1000,
                "first_trade_ms": first_trade_ms,
            }
            try:
                pong = await ws.ping()
                result["ping_ms"] = (await asyncio.wait_for(pong, 2)) * 1000
            except (TimeoutError, WebSocketException) as exc:
                result["ping_error"] = type(exc).__name__
            return result
    except InvalidStatus as exc:
        return {"error": f"http_{exc.response.status_code}"}
    except (TimeoutError, OSError, ValueError, WebSocketException) as exc:
        return {"error": type(exc).__name__}


def summarize(samples):
    timing = {}
    for key in sorted(
        {key for sample in samples for key in sample if key.endswith("_ms")}
    ):
        values = sorted(sample[key] for sample in samples if key in sample)
        timing[key] = {
            f"p{p}": round(values[math.ceil(p * len(values) / 100) - 1], 2)
            for p in (50, 95)
        }
    return {"timings": timing, "samples": samples}


async def measure(names, count):
    for name in names:
        rest, ws = [], []
        url, expected_rest, endpoint, subscription, field, expected_ws = EXCHANGES[name]
        for _ in range(count):
            try:
                rest.append(
                    await asyncio.to_thread(rest_sample, name, url, expected_rest)
                )
            except (ValueError, subprocess.TimeoutExpired) as exc:
                rest.append({"error": type(exc).__name__})
            if rest[-1].get("error") in {"http_429", "http_418", "http_451"}:
                break
            ws.append(
                await websocket_sample(endpoint, subscription, field, expected_ws)
            )
            if ws[-1].get("error") in {"http_429", "http_418", "http_451"}:
                break
            await asyncio.sleep(1)
        print(
            json.dumps(
                {"exchange": name, "rest": summarize(rest), "ws": summarize(ws)}
            ),
            flush=True,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exchange", choices=EXCHANGES, action="append")
    parser.add_argument(
        "--samples", type=int, choices=range(1, 31), default=20, metavar="1..30"
    )
    args = parser.parse_args()
    asyncio.run(measure(args.exchange or EXCHANGES, args.samples))
