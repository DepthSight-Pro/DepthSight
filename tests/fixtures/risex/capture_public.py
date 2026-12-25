"""Manually capture selected public historical RISEx fixtures; offline tests need no RPC."""

import concurrent.futures
import hashlib
import json
import pathlib
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent
RPC = "https://rpc.risechain.com"
HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "User-Agent": "DepthSight public read-only research",
}
PROXIES = {
    "fee_manager": "0x11541dc387b9c307043ea732127df92b80bab52b",
    "perps": "0x53f10facfc8965750494e6965f5d6da39b41d852",
    "orders": "0xe03c1d5081eb2d0e6bfd62a949c5b12efa44f2cd",
    "router": "0xaadde0cea454f2bcb26f46ed54c5709b7bb34a7e",
    "registry": "0x1238991cac4e65902c08213e79909a9c813eebc3",
}
SLOT = "0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc"
TXS = {
    "placement": "0xf6dec8071c6b07845645bfef9ff12e9b38d2e3a29eb35fb861f814f12f554d41",
    "match": "0x775c91b9c6c8fad89371d99a0826a2d4456c13631e0abf6068a598a0811b4682",
    "settlement": "0xafe36f1e583597b58e7c8a9e33effb247737ecf13e53d292e9bf5fcd76a32227",
    "multi_builder": "0xa9e6680374bc7aaf8935a3c08c9c3fa12665a0be8219ba2a766e5ef5d49f1b3b",
    "taker": "0xf5c6b34cea826c009940d043edbfded5093bb88146495a03fac1b7e389a2a2cb",
}
BLOCKS = {
    "placement": "0x1d0f963",
    "match": "0x1d0f965",
    "settlement": "0x1d0f965",
    "multi_builder": "0x1d0fa88",
    "taker": "0x1d0fa66",
}


def rpc(m, p):
    req = urllib.request.Request(
        RPC,
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(),
        headers=HEADERS,
    )
    for k in range(2):
        try:
            d = json.load(urllib.request.urlopen(req, timeout=30))
            if d.get("error") or d.get("result") is None:
                raise RuntimeError(str(d))
            return d["result"]
        except Exception:
            if k:
                raise
            time.sleep(2)


def api(path):
    return json.load(
        urllib.request.urlopen(
            urllib.request.Request("https://api.rise.trade" + path, headers=HEADERS),
            timeout=30,
        )
    )


def save(name, obj):
    p = ROOT / name
    p.write_text(json.dumps(obj, separators=(",", ":"), sort_keys=True) + "\n")
    print(p.name, p.stat().st_size, flush=True)


def pin_one(name, a, b):
    slot = rpc("eth_getStorageAt", [a, SLOT, b])
    impl = ("0x" + slot[-40:]) if int(slot, 16) else a
    code = rpc("eth_getCode", [impl, b])
    return {
        "proxy": a,
        "slot": slot,
        "implementation": impl,
        "code_sha256": hashlib.sha256(bytes.fromhex(code[2:])).hexdigest(),
        "code": code,
    }


def capture():
    # Keep work bounded; prioritize placement/match/settlement before other cases.
    meta = {
        "source": RPC,
        "chain_id": 4153,
        "market": {
            "id": 18,
            "name": "XAG/USDC",
            "step_size": "0.01",
            "step_price": "0.0001",
            "source": "https://api.rise.trade/v1/system/config",
        },
        "historical_calls": {},
        "pins": {},
    }
    save("metadata.json", meta)
    with concurrent.futures.ThreadPoolExecutor(6) as pool:
        work = {}

        def schedule(k, fn, *args):
            work[pool.submit(fn, *args)] = k

        for name, h in TXS.items():
            schedule((name, "receipt"), rpc, "eth_getTransactionReceipt", [h])
            schedule(
                (name, "trace"),
                rpc,
                "debug_traceTransaction",
                [h, {"tracer": "callTracer", "tracerConfig": {"withLog": True}}],
            )
            schedule((name, "transaction"), rpc, "eth_getTransactionByHash", [h])
            if name in ("settlement", "multi_builder", "taker"):
                schedule(
                    (name, "prestate"),
                    rpc,
                    "debug_traceTransaction",
                    [
                        h,
                        {
                            "tracer": "prestateTracer",
                            "tracerConfig": {"diffMode": True},
                        },
                    ],
                )
        for b in sorted(set(BLOCKS.values())):
            schedule(("block", b), rpc, "eth_getBlockByNumber", [b, False])
        schedule(
            ("meta", "finalized_block"),
            rpc,
            "eth_getBlockByNumber",
            ["finalized", False],
        )
        schedule(("meta", "rpc_chain_id"), rpc, "eth_chainId", [])
        schedule(
            ("meta", "market_history"),
            api,
            "/v1/markets/id/18/trade-history?start_time=1798078307000000000&end_time=1798078318000000000&limit=50",
        )
        schedule(("meta", "market_catalog"), api, "/v1/system/config")
        for b in sorted(set(BLOCKS.values())):
            for n, a in PROXIES.items():
                schedule(("pin", n, b), pin_one, n, a, b)
        calls = {}
        for name in ("placement", "settlement", "multi_builder", "taker"):
            for builder in (
                [3, 5] if name == "multi_builder" else [81] if name == "taker" else [3]
            ):
                calls[(name, "builder", str(builder))] = (
                    PROXIES["fee_manager"],
                    "0x18726b21" + f"{builder:064x}",
                    BLOCKS[name],
                )
        calls[("placement", "registry", "12542")] = (
            PROXIES["registry"],
            "0x68501aee" + f"{12542:064x}",
            BLOCKS["placement"],
        )
        for k, (a, c, b) in calls.items():
            schedule(("call", *k), rpc, "eth_call", [{"to": a, "data": c}, b])
        txs = {n: {"hash": h} for n, h in TXS.items()}
        for fut in concurrent.futures.as_completed(work):
            k = work[fut]
            try:
                value = fut.result()
            except Exception as e:
                print("ERROR", k, repr(e), flush=True)
                continue
            if k[0] in txs:
                txs[k[0]][k[1]] = value
                save(k[0] + ".json", txs[k[0]])
            elif k[0] == "block":
                for name, b in BLOCKS.items():
                    if b == k[1]:
                        txs[name]["block"] = value
                        save(name + ".json", txs[name])
            elif k[0] == "meta":
                if k[1] == "market_catalog":
                    # Preserve only the configuration fields used by proof replay.
                    meta[k[1]] = value
                else:
                    meta[k[1]] = value
                save("metadata.json", meta)
            elif k[0] == "pin":
                n, b = k[1:]
                code = value.pop("code")
                cp = ROOT / f"code_{value['implementation'][2:]}.hex"
                if not cp.exists():
                    cp.write_text(code + "\n")
                meta["pins"].setdefault(n, {})[b] = value
                save("metadata.json", meta)
            elif k[0] == "call":
                a, c, b = calls[k[1:]]
                meta["historical_calls"]["/".join(k[1:])] = {
                    "to": a,
                    "data": c,
                    "block": b,
                    "result": value,
                }
                save("metadata.json", meta)


# Every public history request is constrained to the sample account/market/time.
# Retain only the exact matched rows; public data from other orders is not used.
def capture_secondary():
    history_paths = {
        "xag_market_history": "/v1/markets/id/18/trade-history?start_time=1798078307000000000&end_time=1798078318000000000&limit=50",
        "taker_market_history": "/v1/markets/id/17/trade-history?start_time=1798078565000000000&end_time=1798078566000000000&limit=50",
        "multi_market_history": "/v1/markets/id/27/trade-history?start_time=1798078599000000000&end_time=1798078600000000000&limit=50",
        "markets": "/v1/markets",
    }
    exact_orders = {
        "maker": (
            "0xfc20871d25dbca2e3c82324bf1bd1959f646f484",
            18,
            1798078308,
            1798078306,
            "0x000000000000c3fb0000000001d0f96300000000000000df",
        ),
        "taker": (
            "0x457cbb54af7dae13d6eae4d24964146b22ae537b",
            17,
            1798078565,
            1798078565,
            "0x0000000000018fd40000000001d0fa660000000000000173",
        ),
        "multi": (
            "0x7bfee91193d9df2ac0bfe90191d40f23c773c060",
            27,
            1798078599,
            1798078413,
            "0x00000004000025810000000001d0f9ce0000000000000141",
        ),
    }
    for role, (address, market, trade_t, order_t, _) in exact_orders.items():
        for kind, second in (("orders", order_t), ("trades", trade_t)):
            history_paths[role + "_" + kind] = (
                f"/v1/history/{kind}?account={address}&product=perps&market_id={market}"
                f"&start_time={(second - 1) * 10**9}&end_time={(second + 2) * 10**9}&limit=50"
            )
        history_paths[role + "_legacy_trades"] = (
            f"/v1/trade-history?account={address}&market_id={market}"
            f"&start_time={(trade_t - 1) * 10**9}&end_time={(trade_t + 1) * 10**9}&limit=10"
        )
    registry = PROXIES["registry"]
    calls = {
        "match/registry/14063": (registry, "0x68501aee" + f"{14063:064x}", "0x1d0f965"),
        "settlement/registry/12542": (
            registry,
            "0x68501aee" + f"{12542:064x}",
            "0x1d0f965",
        ),
        "taker/registry/25589": (registry, "0x68501aee" + f"{25589:064x}", "0x1d0fa66"),
    }
    historical = {}
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        futures = {pool.submit(api, path): name for name, path in history_paths.items()}
        for future in concurrent.futures.as_completed(futures):
            name = futures[future]
            value = future.result()
            if name == "markets":
                data = value["data"]
                value["data"] = {
                    "markets": [
                        m
                        for m in data["markets"]
                        if m["market_id"] in ("17", "18", "27")
                    ],
                    "cached_at": data.get("cached_at"),
                }
            elif name.split("_", 1)[0] in exact_orders:
                role, kind = name.split("_", 1)
                if kind == "legacy_trades":
                    kind = "trades"
                field = "id" if kind == "orders" else "order_id"
                order_id = exact_orders[role][-1]
                value["data"][kind] = [
                    r for r in value["data"][kind] if r[field] == order_id
                ]
                if len(value["data"][kind]) != 1:
                    raise RuntimeError("Exact historical row is now unavailable")
            save(name + ".json", value)
        futures = {
            pool.submit(rpc, "eth_call", [{"to": a, "data": d}, b]): name
            for name, (a, d, b) in calls.items()
        }
        for future in concurrent.futures.as_completed(futures):
            name = futures[future]
            a, d, b = calls[name]
            historical[name] = {
                "to": a,
                "data": d,
                "block": b,
                "result": future.result(),
            }
    save("additional_calls.json", historical)


def capture_extra():
    maker_filter = {
        "fromBlock": "0x1d0f965",
        "toBlock": hex(0x1D0F965 + 15),
        "address": PROXIES["perps"],
        "topics": [
            "0x572a85e40cc9183c961148c546e88431898ab9938b85992ea5f6577ea06d9888",
            "0x" + f"{18:064x}",
            "0x" + f"{25085:064x}",
        ],
    }
    match_filter = {
        "fromBlock": "0x1d0fa88",
        "toBlock": "0x1d0fa88",
        "address": PROXIES["perps"],
        "topics": [
            "0x3e92827023687af833e2eb9abe60e0726acfc9f7f82839dec79cf9e138b983ff",
            "0x" + f"{27:064x}",
        ],
    }
    maker_logs = rpc("eth_getLogs", [maker_filter])
    multi_logs = rpc("eth_getLogs", [match_filter])
    save(
        "maker_settlement_log_query.json",
        {"params": [maker_filter], "result": maker_logs},
    )
    save("multi_match_log_query.json", {"params": [match_filter], "result": multi_logs})
    candidates = [
        log for log in maker_logs if log["transactionHash"] != TXS["settlement"]
    ]
    multi_matches = [log for log in multi_logs if int(log["logIndex"], 16) == 62]
    if len(candidates) != 1 or len(multi_matches) != 1:
        raise RuntimeError(
            "Historical sample no longer matches the recorded candidate identities"
        )
    extra = {"other_settlement": candidates[0], "multi_match": multi_matches[0]}
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        for name, log in extra.items():
            h, b = log["transactionHash"], log["blockNumber"]
            spec = {
                "receipt": ("eth_getTransactionReceipt", [h]),
                "trace": (
                    "debug_traceTransaction",
                    [h, {"tracer": "callTracer", "tracerConfig": {"withLog": True}}],
                ),
                "transaction": ("eth_getTransactionByHash", [h]),
                "block": ("eth_getBlockByNumber", [b, False]),
            }
            if name == "other_settlement":
                spec["prestate"] = (
                    "debug_traceTransaction",
                    [
                        h,
                        {
                            "tracer": "prestateTracer",
                            "tracerConfig": {"diffMode": True},
                        },
                    ],
                )
            futures = {k: pool.submit(rpc, *v) for k, v in spec.items()}
            obj = {"hash": h, **{k: f.result() for k, f in futures.items()}}
            save(name + ".json", obj)
        b = candidates[0]["blockNumber"]
        pins = {}
        futures = {pool.submit(pin_one, n, a, b): n for n, a in PROXIES.items()}
        for f in concurrent.futures.as_completed(futures):
            name = futures[f]
            value = f.result()
            code = value.pop("code")
            cp = ROOT / f"code_{value['implementation'][2:]}.hex"
            if not cp.exists():
                cp.write_text(code + "\n")
            pins[name] = {b: value}
        save("additional_pins.json", pins)


def capture_multi_placement():
    b = "0x1d0f9ce"
    placement_filter = {
        "fromBlock": b,
        "toBlock": b,
        "address": PROXIES["orders"],
        "topics": [
            "0x91b555b0d6e41c11a3e63bf27ce5de22d51f82ff6127a7aa895593945a344b5c",
            "0x" + PROXIES["perps"][2:].rjust(64, "0"),
            "0x" + f"{27:064x}",
            "0x" + f"{int('400002581', 16):064x}",
        ],
    }
    settle_filter = {
        "fromBlock": "0x1d0fa88",
        "toBlock": hex(0x1D0FA88 + 15),
        "address": PROXIES["perps"],
        "topics": [
            "0x572a85e40cc9183c961148c546e88431898ab9938b85992ea5f6577ea06d9888",
            "0x" + f"{27:064x}",
            "0x" + f"{int('2000012c0', 16):064x}",
        ],
    }
    placement_logs = rpc("eth_getLogs", [placement_filter])
    settlement_logs = rpc("eth_getLogs", [settle_filter])
    save(
        "multi_placement_log_query.json",
        {"params": [placement_filter], "result": placement_logs},
    )
    save(
        "multi_settlement_log_query.json",
        {"params": [settle_filter], "result": settlement_logs},
    )
    exact = [log for log in placement_logs if int(log["logIndex"], 16) == 321]
    if len(exact) != 1:
        raise RuntimeError("The historical placement sample is unavailable")
    h = exact[0]["transactionHash"]
    expected = "0xdcd160cec7886c6357150237eb4ef84505484f8034ad6ba4b5a41b889d37422b"
    if h != expected:
        raise RuntimeError("Historical transaction identity changed")
    spec = {
        "receipt": ("eth_getTransactionReceipt", [h]),
        "trace": (
            "debug_traceTransaction",
            [h, {"tracer": "callTracer", "tracerConfig": {"withLog": True}}],
        ),
        "transaction": ("eth_getTransactionByHash", [h]),
        "block": ("eth_getBlockByNumber", [b, False]),
    }
    registry = PROXIES["registry"]
    calls = {
        "multi_placement/registry/2400": (registry, "0x68501aee" + f"{2400:064x}", b),
        "multi_builder/registry/2400": (
            registry,
            "0x68501aee" + f"{2400:064x}",
            "0x1d0fa88",
        ),
        "multi_placement/builder/3": (
            PROXIES["fee_manager"],
            "0x18726b21" + f"{3:064x}",
            b,
        ),
    }
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        futures = {k: pool.submit(rpc, *v) for k, v in spec.items()}
        save(
            "multi_placement.json",
            {"hash": h, **{k: f.result() for k, f in futures.items()}},
        )
        futures = {
            pool.submit(rpc, "eth_call", [{"to": a, "data": d}, height]): name
            for name, (a, d, height) in calls.items()
        }
        historical = {}
        for f in concurrent.futures.as_completed(futures):
            name = futures[f]
            a, d, height = calls[name]
            historical[name] = {
                "to": a,
                "data": d,
                "block": height,
                "result": f.result(),
            }
        save("multi_placement_calls.json", historical)
        pins = {}
        futures = {pool.submit(pin_one, n, a, b): n for n, a in PROXIES.items()}
        for f in concurrent.futures.as_completed(futures):
            name = futures[f]
            v = f.result()
            code = v.pop("code")
            cp = ROOT / f"code_{v['implementation'][2:]}.hex"
            if not cp.exists():
                cp.write_text(code + "\n")
            pins[name] = {b: v}
        save("multi_placement_pins.json", pins)


if __name__ == "__main__":
    from pack_public import pack

    capture()
    capture_secondary()
    capture_extra()
    capture_multi_placement()
    pack()
