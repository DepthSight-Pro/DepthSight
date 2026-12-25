"""Exact read-only closure evidence for the fenced RISEx Testnet startup path."""

from datetime import timezone
from email.utils import parsedate_to_datetime
from math import isfinite
from time import time

import aiohttp

from bot_module.exchanges.native.accounts import NativeAccounts, _payload
from bot_module.exchanges.native.catalog import NativeVenueError, decimal, integer
from bot_module.exchanges.native.public import NativePublicMarket
from bot_module.exchanges.native.signing import risex_client_id
from bot_module.exchanges.native.wallet_protocol import OwnerProtocol


TERMINAL = frozenset({"FILLED", "CANCELED"})
READS = {
    "/v1/positions": "positions",
    "/v1/orders": "orders",
    "/v1/orders/open": "orders",
    "/v1/orders/tpsl": "orders",
}
MAX_RESPONSE_AGE = 20  # Recovery-only; ordinary live account reads are unchanged.


async def require_fresh_risex_response(_session, _context, params, *, not_before=None):
    if params.url.path not in READS or not 200 <= params.response.status < 300:
        return
    headers = params.response.headers
    try:
        date = parsedate_to_datetime(headers["Date"])
        if date.tzinfo is None:
            raise ValueError("Missing Date timezone")
        observed = date.astimezone(timezone.utc).timestamp()
        age = time() - observed
        cache_age = int(headers.get("Age", "0"))
    except (KeyError, ValueError, TypeError, OverflowError) as exc:
        raise NativeVenueError("RISEx account read freshness is unproven") from exc
    if not -5 <= age <= MAX_RESPONSE_AGE or cache_age != 0:
        raise NativeVenueError("RISEx account read is stale or cached")
    if not_before is not None and (
        type(not_before) not in (int, float)
        or not isfinite(not_before)
        or observed < not_before
    ):
        raise NativeVenueError(
            "RISEx account response predates the fenced safety window"
        )


def _pagination_int(value, minimum, maximum):
    # Wire pagination fields are unsigned decimal strings or JSON integers.
    # Decimal/scientific/fractional values and booleans are not an inventory total.
    if type(value) is not int and not (
        isinstance(value, str) and value.isascii() and value.isdigit()
    ):
        raise NativeVenueError("Malformed RISEx account pagination integer")
    return integer(value, minimum, maximum)


def _request_int(params, name, default, minimum, maximum):
    """Read just the pagination field, preserving repeated status filters."""
    items = (
        ()
        if params is None
        else (params.items() if hasattr(params, "items") else params)
    )
    values = [value for key, value in items if key == name]
    if len(values) > 1:
        raise NativeVenueError("RISEx account read has ambiguous pagination")
    return _pagination_int(values[0] if values else default, minimum, maximum)


def _complete_page(body, rows, path, params):
    """Reject malformed or contradictory pagination before accepting emptiness.

    Recovery only: these extra requirements are not imposed on ordinary live
    market/account reads. A valid empty result must be a complete first page.
    """
    if path in {"/v1/positions", "/v1/orders"}:
        page = _request_int(params, "page", 1, 1, 2**31 - 1)
        key = "page_size" if path == "/v1/positions" else "limit"
        limit = _request_int(params, key, 100, 1, 100)
        has_next = body.get("has_next_page")
        if (
            type(has_next) is not bool
            or len(rows) > limit
            or (has_next and len(rows) != limit)
            or (page != 1 and not rows)
            or ("page" in body and _pagination_int(body["page"], 1, 2**31 - 1) != page)
        ):
            raise NativeVenueError("RISEx account read has an incomplete page")
        return
    limit = _request_int(params, "limit", 100, 1, 100)
    if path == "/v1/orders/open":
        offset = _request_int(params, "start_index", 0, 0, 2**31 - 1)
        total = _pagination_int(body["total_orders"], 0, 2**31 - 1)
        if (
            "start_index" in body
            and _pagination_int(body["start_index"], 0, 2**31 - 1) != offset
        ):
            raise NativeVenueError("RISEx account read has inconsistent pagination")
    else:
        page = _request_int(params, "page", 1, 1, 2**31 - 1)
        offset = (page - 1) * limit
        total = _pagination_int(body["total"], 0, 2**31 - 1)
        if "page" in body and _pagination_int(body["page"], 1, 2**31 - 1) != page:
            raise NativeVenueError("RISEx account read has inconsistent pagination")
    end = offset + len(rows)
    if (
        len(rows) > limit
        or end > total
        or (end < total and len(rows) != limit)
        or (offset and not rows)
        or (
            "has_next_page" in body
            and (
                type(body["has_next_page"]) is not bool
                or body["has_next_page"] is not (end < total)
            )
        )
    ):
        raise NativeVenueError(
            "RISEx account read has inconsistent totals or incomplete page"
        )


class RecoveryMarket(NativePublicMarket):
    async def get(self, path, params=None):
        result = await super().get(path, params)
        if path not in READS:
            return result
        body = _payload(result)
        rows = body.get(READS[path]) if isinstance(body, dict) else None
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise NativeVenueError("RISEx account read has a malformed row list")
        try:
            _complete_page(body, rows, path, params)
        except (KeyError, TypeError, ArithmeticError, NativeVenueError) as exc:
            raise NativeVenueError(
                "RISEx account read has inconsistent or incomplete pagination"
            ) from exc
        return result


async def _exact_order(accounts, network, symbol, durable_ref, venue_ref):
    prefix = ":".join(
        (network.venue, network.name, str(network.chain_id), accounts.account)
    )
    wire_ref = str(risex_client_id(prefix, durable_ref))
    row = await (
        accounts.order(symbol, venue_ref)
        if venue_ref
        else accounts.order_by_client(symbol, wire_ref)
    )
    if (
        not row
        or not row.get("orderId")
        or row["symbol"] != symbol
        or row["quoteAsset"] != "USDC"
        or row["isAlgo"] is not False
        or str(row["clientOrderId"]) != wire_ref
        or (venue_ref and str(row["orderId"]) != venue_ref)
        or row["status"] not in TERMINAL
        or not 0 < decimal(row["executedQty"]) <= decimal(row["origQty"])
    ):
        raise NativeVenueError("RISEx exact terminal order is not yet confirmed")
    return row


async def confirm_retired_risex_risk(accounts, network, plan, *, now_seconds):
    """Show actual inventory, not a historical rejection for an unacknowledged SL."""
    confirmed = None
    for _ in range(2):
        entry = await _exact_order(
            accounts,
            network,
            plan["symbol"],
            plan["entry_ref"],
            plan["entry_order_id"],
        )
        close = await _exact_order(
            accounts,
            network,
            plan["symbol"],
            plan["close_ref"],
            plan["close_order_id"],
        )
        entry_ms = integer(entry["transactTime"], 1, 2**63 - 1)
        close_ms = integer(close["transactTime"], 1, 2**63 - 1)
        quantity = decimal(entry["executedQty"])
        if (
            entry["side"] != plan["entry_side"]
            or entry["reduceOnly"] is not False
            or close["side"] != plan["close_side"]
            or close["reduceOnly"] is not True
            or close["orderId"] == entry["orderId"]
            or quantity != decimal(close["executedQty"])
            or not entry_ms <= close_ms <= (now_seconds + 5) * 1000
            or any(
                not entry_ms - 5000 <= created_ms <= close_ms + 5000
                for created_ms in plan["stop_creations_ms"]
            )
        ):
            raise NativeVenueError("RISEx close does not settle the saved entry")
        # All markets, not just the affected symbol. Conditional reads include
        # accepted, triggered and pending orders; no blind cancel or resubmit.
        positions, regular, conditional = (
            await accounts.positions(),
            await accounts.open_orders(),
            await accounts.conditional_orders(),
        )
        if (
            any(decimal(row["positionAmt"]) for row in positions)
            or regular
            or conditional
        ):
            raise NativeVenueError("RISEx Testnet still reports native obligations")
        snapshot = {
            "source": "risex_testnet_exact_venue_close_and_flat_reads",
            "complete_reads": 2,
            "entry_order_id": str(entry["orderId"]),
            "close_order_id": str(close["orderId"]),
            "entry_time_ms": entry_ms,
            "close_time_ms": close_ms,
            "matched_quantity": str(quantity),
            "history_status": "venue_close_verified_no_accounting_change",
        }
        if confirmed is not None and snapshot != confirmed:
            raise NativeVenueError("RISEx terminal history changed during recovery")
        confirmed = snapshot
    return confirmed


async def reconcile_interrupted_risex(network, binding, plan):
    if (network.venue, network.name) != ("risex", "testnet"):
        raise NativeVenueError("RISEx interrupted recovery requires Testnet scope")
    trace = aiohttp.TraceConfig()
    trace.on_request_end.append(require_fresh_risex_response)
    async with aiohttp.ClientSession(
        headers={"Cache-Control": "no-cache, no-store"},
        trace_configs=[trace],
        trust_env=False,
    ) as session:
        public = RecoveryMarket("risex", sandbox=True, session=session)
        protocol = OwnerProtocol(network, session, policy=None, public=public)
        await protocol.verify_delegation(binding, int(time()))
        accounts = NativeAccounts(
            public, account=binding["account"], owner_wallet=binding["owner"]
        )
        return await confirm_retired_risex_risk(
            accounts, network, plan, now_seconds=time()
        )
