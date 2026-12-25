"""Pack manually captured public RPC evidence as reviewable JSON gzip/base64.

For each capture, preserve receipts, ordered traces, prestate deltas, exact
transaction and canonical block, market history, and actual historical pins.
The code file is optional for an offline RPC stub; implementation hashes
remain in metadata. Both outputs are text for environments without binary
file-transfer support.
"""

import base64
import gzip
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def read(name):
    return json.loads((ROOT / (name + ".json")).read_text())


def write(name, value):
    raw = json.dumps(value, separators=(",", ":"), sort_keys=True).encode()
    compressed = base64.b64encode(gzip.compress(raw, mtime=0))
    (ROOT / (name + ".json.gz.b64")).write_bytes(compressed + b"\n")
    print(name, len(compressed), hashlib.sha256(raw).hexdigest())


def pack():
    meta = read("metadata")
    meta["historical_calls"].update(read("additional_calls"))
    meta["market"]["source"] = "https://api.rise.trade/v1/markets"
    txs = {
        name: read(name)
        for name in ("placement", "match", "settlement", "multi_builder", "taker")
    }
    txs["multi_match"] = read("multi_match")
    txs["multi_placement"] = read("multi_placement")
    meta["historical_calls"].update(read("multi_placement_calls"))
    for name, pins in read("multi_placement_pins").items():
        meta["pins"].setdefault(name, {}).update(pins)
    # This candidate uses the same maker/position in the searched window but
    # a different match sequence; it prevents false uniqueness assumptions.
    if (ROOT / "additional_pins.json").exists() and (
        ROOT / "other_settlement.json"
    ).exists():
        other = read("other_settlement")
        if {"hash", "receipt", "trace", "transaction", "prestate", "block"} <= set(
            other
        ):
            txs["other_settlement"] = other
            for name, pins in read("additional_pins").items():
                meta["pins"].setdefault(name, {}).update(pins)
    histories = {
        name: read(name + "_market_history") for name in ("xag", "multi", "taker")
    }
    # Retain only rows tied to the two exact public proof examples.
    account_ids = {
        "maker": "0x000000000000c3fb0000000001d0f96300000000000000df",
        "taker": "0x0000000000018fd40000000001d0fa660000000000000173",
        "multi": "0x00000004000025810000000001d0f9ce0000000000000141",
    }
    account_history = {}
    for name, order_id in account_ids.items():
        account_history[name] = {}
        for kind in ("orders", "trades", "legacy_trades"):
            response = read(name + "_" + kind)
            key = "orders" if kind == "orders" else "trades"
            id_field = "id" if key == "orders" else "order_id"
            response["data"][key] = [
                row for row in response["data"][key] if row[id_field] == order_id
            ]
            assert len(response["data"][key]) == 1
            account_history[name][kind] = response
    # market_catalog is non-historical deployment configuration. Every
    # historical contract identity used by replay is in metadata.pins.
    write(
        "mainnet_public",
        {
            "metadata": meta,
            "txs": txs,
            "market_history": histories,
            "markets": read("markets"),
            "account_history": account_history,
            "log_queries": {
                "maker_settlement": read("maker_settlement_log_query"),
                "multi_match": read("multi_match_log_query"),
                "multi_placement": read("multi_placement_log_query"),
                "multi_settlement": read("multi_settlement_log_query"),
            },
        },
    )
    # Decode exact binary code to eliminate hex representation inflation,
    # then compress and store as a map of implementation -> hex at load.
    # This separate file can be omitted when replay mocks pin verification.
    codes = {}
    for p in ROOT.glob("code_*.hex"):
        address = "0x" + p.stem.removeprefix("code_")
        raw = bytes.fromhex(p.read_text().strip()[2:])
        codes[address] = base64.b64encode(gzip.compress(raw, mtime=0)).decode()
    write("mainnet_code", codes)


if __name__ == "__main__":
    pack()
