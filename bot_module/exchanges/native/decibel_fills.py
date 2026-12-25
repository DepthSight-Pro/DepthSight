"""Decode exact Decibel fills for runtime reconciliation, not reward credit."""

from decimal import Decimal

from .catalog import NativeVenueError, aptos_address, integer
from .decibel_deployments import decibel_package


def _option(value):
    vec = value.get("vec") if isinstance(value, dict) else value
    if not isinstance(vec, list) or len(vec) > 1:
        raise NativeVenueError("Malformed Decibel Move Option")
    return vec[0] if vec else None


def _variant(value):
    return value.get("__variant__") if isinstance(value, dict) else value


def receipt_order_fills(
    tx, *, network, account, market, order_id, client_order_id=None
):
    if tx.get("type") != "user_transaction" or tx.get("success") is not True:
        raise NativeVenueError(
            "Decibel fill read requires a successful committed Aptos transaction"
        )
    package = decibel_package(network)
    out = {}
    for event in tx["events"]:
        spec = event["type"].split("::")
        if (
            len(spec) != 3
            or spec[1:] != ["perp_positions", "TradeEvent"]
            or aptos_address(spec[0]) != package
        ):
            continue
        row = event["data"]
        addr = row["market"]
        if isinstance(addr, dict):
            addr = addr["inner"]
        if (
            aptos_address(row["account"]) != account
            or aptos_address(addr) != market.native_id
        ):
            continue
        oid = _option(row["order_id"])
        if isinstance(oid, dict):
            oid = oid["order_id"]
        if oid is None or str(oid) != str(order_id):
            continue
        if (
            client_order_id is not None
            and _option(row.get("client_order_id")) != client_order_id
        ):
            raise NativeVenueError(
                "Aptos trade event contains the wrong Decibel client order reference"
            )
        side = {
            "OpenLong": "BUY",
            "CloseShort": "BUY",
            "OpenShort": "SELL",
            "CloseLong": "SELL",
        }.get(_variant(row["action"]))
        if _variant(row["source"]) != "OrderFill" or side is None:
            raise NativeVenueError(
                "Decibel receipt cannot show normal execution direction for this order"
            )
        if market.px_decimals is None or market.sz_decimals is None:
            raise NativeVenueError("Decibel fill market lacks precision")
        amount = Decimal(integer(row["size"], 1, 2**64 - 1)).scaleb(-market.sz_decimals)
        price = Decimal(integer(row["price"], 1, 2**64 - 1)).scaleb(-market.px_decimals)
        fill_id = str(row["fill_id"])
        if not fill_id or fill_id in out:
            raise NativeVenueError("Missing or duplicated Decibel execution identity")
        out[fill_id] = (amount, price, side)
    return out


async def verified_decibel_average(accounts, rpc, symbol, order_id, amount, side):
    """Read exact Aptos fill evidence without a signing account or key."""
    import asyncio
    from .catalog import amount_string, decimal
    from .execution import IndeterminateOrder

    market = (await accounts.public.catalog()).resolve(symbol)
    if await rpc.chain_id() != accounts.network.chain_id:
        raise IndeterminateOrder("Aptos fill reconciliation chain mismatch")
    if side not in {"BUY", "SELL"} or not decimal(amount) > 0:
        raise IndeterminateOrder("Invalid Decibel execution request")
    recent = await accounts.trade_history(symbol, limit=60)
    # The documented REST feed may omit order IDs. Use its versions only
    # as bounded locators and independently match the committed order ID.
    versions = []
    for item in recent:
        if item.get("order") not in (None, str(order_id)) or item.get("side") not in (
            None,
            side.lower(),
        ):
            continue
        ver = integer(item["chainLocator"], 1, 2**64 - 1)
        if ver not in versions:
            versions.append(ver)
    fills = {}
    for start in range(0, min(len(versions), 12), 3):
        group = versions[start : start + 3]
        receipts = await asyncio.gather(
            *(rpc.transaction_by_version(ver) for ver in group)
        )
        for version, tx in zip(group, receipts):
            if integer(tx["version"], 1, 2**64 - 1) != version:
                raise IndeterminateOrder("Decibel independent fill locator mismatch")
            current = receipt_order_fills(
                tx,
                network=accounts.network,
                account=accounts.account,
                market=market,
                order_id=order_id,
            )
            if set(current) & set(fills) or any(
                s != side for _, _, s in current.values()
            ):
                raise IndeterminateOrder(
                    "Decibel received duplicate or wrong-direction order fills"
                )
            fills.update(current)
        total = sum((q for q, _, _ in fills.values()), decimal(0))
        if total > decimal(amount):
            raise IndeterminateOrder(
                "Decibel verified executions exceed cumulative fill size"
            )
        if total == decimal(amount):
            return amount_string(sum(q * p for q, p, _ in fills.values()) / total)
    raise IndeterminateOrder(
        "Decibel fills do not prove this order's cumulative size and price"
    )
