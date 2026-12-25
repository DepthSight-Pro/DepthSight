"""Check exchange evidence on dedicated Testnet endpoints without sending orders."""

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
from time import time_ns


async def probe(require_flat, symbol, client_id, algo):
    from bot_module.exchanges.ccxt_executor import CcxtExecutor
    from bot_module.trading_ownership import BinanceCheckpointExchange

    executor = CcxtExecutor(
        exchange_id="binance",
        api_key=os.environ["TESTNET_BINANCE_API_KEY"],
        api_secret=os.environ["TESTNET_BINANCE_API_SECRET"],
        sandbox=True,
        market_type="futures_usdtm",
    )
    try:
        proof = BinanceCheckpointExchange(executor, sandbox=True)
        positions, orders = await asyncio.wait_for(proof.obligations(), timeout=30)
        if require_flat and (positions or orders):
            raise ValueError("The Demo Futures account has outstanding obligations")
        found = None
        if client_id:
            found = await asyncio.wait_for(
                proof.has_order(symbol, client_id, algo), timeout=15
            )
            if not found:
                raise ValueError(
                    "The exchange did not positively identify the test order"
                )
        return {
            "exchange": "binance-demo-futures",
            "positions": len(positions),
            "orders": len(orders),
            "known_order_confirmed": found,
        }
    finally:
        await executor.close()


async def signed_read(client, credentials, url, path, **headers):
    timestamp = str(time_ns() // 1_000_000)
    key, secret, passphrase = credentials
    digest = hmac.digest(secret.encode(), f"{timestamp}GET{path}".encode(), "sha256")
    reply = await client.get(
        url + path,
        headers={
            "ACCESS-KEY": key,
            "ACCESS-PASSPHRASE": passphrase,
            "ACCESS-TIMESTAMP": timestamp,
            "ACCESS-SIGN": base64.b64encode(digest).decode(),
            **headers,
        },
    )
    reply.raise_for_status()
    return reply.json()


async def probe_venue(venue):
    import httpx

    # No proxy, endpoint override or HTTP redirect may forward demo credentials.
    async with httpx.AsyncClient(
        timeout=10, trust_env=False, follow_redirects=False
    ) as client:
        if venue == "hyperliquid-testnet":
            from eth_account import Account

            wallet = os.environ["TESTNET_HYPERLIQUID_WALLET"].lower()
            if not re.fullmatch(r"0x[0-9a-f]{40}", wallet):
                raise ValueError("Invalid Testnet wallet address")
            signer = Account.from_key(
                os.environ["TESTNET_HYPERLIQUID_AGENT_KEY"]
            ).address.lower()
            reply = await client.post(
                "https://api.hyperliquid-testnet.xyz/info",
                json={"type": "userRole", "user": signer},
            )
            reply.raise_for_status()
            role = reply.json()
            if role["role"] != "agent" or role["data"]["user"].lower() != wallet:
                raise ValueError(
                    "The agent is not registered to the expected Testnet wallet"
                )
            return {
                "exchange": venue,
                "account_ref": hashlib.sha256(wallet.encode()).hexdigest(),
            }

        name = "BITGET" if venue == "bitget-demo" else "WEEX"
        credentials = tuple(
            os.environ[f"TESTNET_{name}_{field}"]
            for field in ("API_KEY", "API_SECRET", "PASSPHRASE")
        )
        if venue == "bitget-demo":
            url = "https://api.bitget.com"
            account = await signed_read(
                client, credentials, url, "/api/v3/account/info", paptrading="1"
            )
            settings = await signed_read(
                client, credentials, url, "/api/v3/account/settings", paptrading="1"
            )
            uid = account["data"]["userId"]
            if (
                account["code"] != "00000"
                or settings["code"] != "00000"
                or not re.fullmatch(r"[1-9][0-9]{0,31}", uid)
                or settings["data"]["uid"] != uid
            ):
                raise ValueError("Bitget Demo identity could not be confirmed")
            return {
                "exchange": venue,
                "account_ref": hashlib.sha256(uid.encode()).hexdigest(),
                "one_way": settings["data"]["holdMode"] == "one_way_mode",
            }
        url = "https://api-sim.weex.com"
        settings = await signed_read(
            client, credentials, url, "/capi/v3/account/accountConfig"
        )
        positions = await signed_read(
            client, credentials, url, "/capi/v3/account/position/allPosition"
        )
        if type(settings["dualSidePosition"]) is not bool or not isinstance(
            positions, list
        ):
            raise ValueError("WEEX did not return the required futures account views")
        return {
            "exchange": venue,
            "one_way": not settings["dualSidePosition"],
            "positions": len(positions),
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--confirm",
        required=True,
        choices=(
            "binance-demo-futures",
            "bitget-demo",
            "weex-simulation",
            "hyperliquid-testnet",
        ),
    )
    parser.add_argument("--require-flat", action="store_true")
    parser.add_argument("--symbol")
    parser.add_argument("--client-id")
    parser.add_argument("--algo", action="store_true")
    args = parser.parse_args()
    if args.confirm != "binance-demo-futures" and (
        args.require_flat or args.symbol or args.client_id or args.algo
    ):
        parser.error(
            "Flat-account and order confirmation currently require Binance Demo Futures"
        )
    if args.symbol or args.client_id or args.algo:
        if not (
            re.fullmatch(r"[A-Z0-9]+USDT", args.symbol or "")
            and re.fullmatch(r"[a-zA-Z0-9._:/-]{1,36}", args.client_id or "")
        ):
            parser.error("Order confirmation requires a USD-M symbol and its client ID")
    try:
        if os.getenv("ACTIVE_TRADING_ENVIRONMENT") != "testnet":
            raise ValueError("This probe requires an explicit testnet environment")
        action = (
            probe(args.require_flat, args.symbol, args.client_id, args.algo)
            if args.confirm == "binance-demo-futures"
            else probe_venue(args.confirm)
        )
        print(json.dumps(asyncio.run(action)))
    except Exception as exc:
        # Exchange errors can contain authenticated request metadata.
        parser.exit(1, f"{args.confirm} probe failed ({type(exc).__name__}).\n")


if __name__ == "__main__":
    main()
