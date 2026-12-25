"""Authoritative USDC perpetual catalog normalization for RISEx and Decibel."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
import re
from typing import Any, Iterable, Mapping


class NativeVenueError(ValueError):
    """The requested market or payload cannot be positively verified."""


class NativeReadUnavailable(NativeVenueError):
    """A read-only native observation cannot currently be completed."""


def native_retryable_read_status(status):
    return (
        isinstance(status, int)
        and not isinstance(status, bool)
        and (status in {408, 429} or 500 <= status <= 599)
    )


@dataclass(frozen=True)
class Network:
    venue: str
    name: str
    chain_id: int
    rest_url: str
    websocket_url: str


NETWORKS = {
    ("risex", "mainnet"): Network(
        "risex", "mainnet", 4153, "https://api.rise.trade", "wss://ws.rise.trade/ws"
    ),
    ("risex", "testnet"): Network(
        "risex",
        "testnet",
        11155931,
        "https://api.testnet.rise.trade",
        "wss://api.testnet.rise.trade/ws/",
    ),
    ("decibel", "mainnet"): Network(
        "decibel",
        "mainnet",
        1,
        "https://api.mainnet.aptoslabs.com/decibel",
        "wss://api.mainnet.aptoslabs.com/decibel/ws",
    ),
    ("decibel", "testnet"): Network(
        "decibel",
        "testnet",
        2,
        "https://api.testnet.aptoslabs.com/decibel",
        "wss://api.testnet.aptoslabs.com/decibel/ws",
    ),
}


def network_for(exchange_id: str, sandbox: bool | None = None) -> Network:
    value = exchange_id.strip().lower()
    tagged = value.endswith("_testnet")
    if tagged and sandbox is False:
        raise NativeVenueError("Explicit testnet venue cannot use mainnet")
    venue = value.removesuffix("_testnet")
    try:
        return NETWORKS[(venue, "testnet" if tagged or sandbox else "mainnet")]
    except KeyError as exc:
        raise NativeVenueError("Unsupported native perp venue") from exc


def decimal(value: Any) -> Decimal:
    if value is None or isinstance(value, bool):
        raise NativeVenueError("Missing numeric field")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise NativeVenueError("Malformed numeric field") from exc
    if not result.is_finite():
        raise NativeVenueError("Non-finite numeric field")
    return result


def positive(value: Any) -> Decimal:
    result = decimal(value)
    if result <= 0:
        raise NativeVenueError("Non-positive numeric field")
    return result


def integer(value: Any, minimum: int, maximum: int) -> int:
    v = decimal(value)
    if v != v.to_integral_value() or v < minimum or v > maximum:
        raise NativeVenueError("Integer outside supported range")
    return int(v)


def amount_string(value: Any) -> str:
    return format(decimal(value), "f")


def aptos_address(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch("0x[0-9A-Fa-f]{1,64}", value):
        raise NativeVenueError("Invalid Aptos address")
    return "0x" + value[2:].lower().zfill(64)


def base_symbol(name: str, quotes: frozenset[str]) -> str:
    if not isinstance(name, str):
        raise NativeVenueError("Invalid market name")
    clean = name.strip().upper()
    pair = re.fullmatch(r"([A-Z0-9][A-Z0-9_.-]{0,39})[/_-]([A-Z0-9]+)", clean)
    if not pair or pair.group(2) not in quotes:
        raise NativeVenueError("Not a supported USD-quoted perpetual")
    return pair.group(1)


@dataclass(frozen=True)
class Market:
    native_id: str
    native_name: str
    base: str
    tick: Decimal
    lot: Decimal
    minimum: Decimal
    mode: str
    kind: str
    px_decimals: int | None = None
    sz_decimals: int | None = None
    quote: str = "USDC"

    @property
    def symbol(self) -> str:
        # The existing linear runtime uses this lookup namespace even on
        # USDC-settled markets. This is not a quote currency conversion.
        return self.base + "USDT"

    @property
    def pair(self) -> str:
        return f"{self.base}/{self.quote}:{self.quote}"

    @property
    def active(self) -> bool:
        return self.mode in {"OPEN", "ACTIVE", "TRADING"}

    def price_ticks(self, price: Any, *, buy: bool) -> int:
        return int(
            (positive(price) / self.tick).to_integral_value(
                rounding=ROUND_FLOOR if buy else ROUND_CEILING
            )
        )

    def size_lots(self, size: Any) -> int:
        count = int((positive(size) / self.lot).to_integral_value(rounding=ROUND_FLOOR))
        if not count or count * self.lot < self.minimum:
            raise NativeVenueError("Quantity does not meet the market minimum")
        return count

    def exchange_info(self) -> dict:
        lot = {
            "minQty": amount_string(self.minimum),
            "stepSize": amount_string(self.lot),
        }
        return {
            "symbol": self.symbol,
            "pair": self.pair,
            "marketId": self.native_id,
            "baseAsset": self.base,
            "quoteAsset": self.quote,
            "settleAsset": self.quote,
            "status": "TRADING" if self.active else self.mode,
            "contractType": "PERPETUAL",
            "isSpotTradingAllowed": False,
            "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": amount_string(self.tick)},
                {"filterType": "LOT_SIZE", **lot},
                {"filterType": "MARKET_LOT_SIZE", **lot},
            ],
        }


class Catalog:
    def __init__(
        self, markets: Iterable[Market], *, reconcile_halted_aliases: bool = False
    ) -> None:
        self.by_symbol: dict[str, Market] = {}
        self.by_native_id: dict[str, Market] = {}
        self._aliases: dict[str, Market] = {}
        grouped: dict[str, list[Market]] = {}
        for market in markets:
            if market.native_id in self.by_native_id:
                raise NativeVenueError("Ambiguous perpetual market identity")
            self.by_native_id[market.native_id] = market
            grouped.setdefault(market.symbol, []).append(market)
        for symbol, group in grouped.items():
            if len(group) == 1:
                market = group[0]
            else:
                current = [item for item in group if item.mode != "HALTED"]
                if not reconcile_halted_aliases or len(current) > 1:
                    raise NativeVenueError("Ambiguous perpetual market identity")
                if not current:
                    # Positions/history can still resolve exact native IDs,
                    # but a symbol cannot safely choose a retired contract.
                    continue
                market = current[0]
            self.by_symbol[symbol] = market
            for alias in (
                market.symbol,
                market.pair,
                market.base + market.quote,
                market.native_name,
            ):
                key = alias.strip().upper()
                if key in self._aliases and self._aliases[key] != market:
                    raise NativeVenueError("Ambiguous perpetual market alias")
                self._aliases[key] = market

    def resolve(self, symbol: str) -> Market:
        try:
            return self._aliases[symbol.strip().upper()]
        except KeyError as exc:
            raise NativeVenueError(
                f"Unsupported native perpetual market: {symbol}"
            ) from exc


def _mode(value: Any) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip().upper().replace("-", "_").replace(" ", "_")
    return "UNKNOWN"


def parse_risex_catalog(document: Mapping) -> Catalog:
    payload = document.get("data", document)
    rows = payload.get("markets") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list):
        raise NativeVenueError("RISEx response lacks a markets list")
    result = []
    ids = set()
    for row in rows:
        conf = row["config"]
        mid = integer(row["market_id"], 0, 32767)
        if mid in ids:
            raise NativeVenueError("Ambiguous RISEx native market ID")
        ids.add(mid)
        name = conf["name"]
        # An inactive row is not tradable even when the on-chain lock is
        # still open. Mainnet retains deprecated DOGE/USDC in this state.
        halted = row.get("active") is False or conf.get("unlocked") is False
        symbol_name = name
        if halted and isinstance(name, str):
            # Retired markets remain in the live catalog as e.g.
            # DOGE/USDC [deprecated-1779950366]. Keep the exact ID so
            # outstanding exposure cannot disappear from account reads.
            symbol_name = re.sub(
                r" \[deprecated-[0-9]+\]$", "", name, flags=re.IGNORECASE
            )
        try:
            base = base_symbol(symbol_name, frozenset({"USDC"}))
        except NativeVenueError:
            if (
                halted
                and isinstance(name, str)
                and re.fullmatch(r"[A-Za-z0-9.-]{1,40}/USD", name)
            ):
                # The testnet advertises locked legacy non-USDC rows. They
                # are not a supported USDC instrument; an obligation on
                # such an ID still fails closed instead of appearing flat.
                continue
            raise
        result.append(
            Market(
                str(mid),
                name,
                base,
                positive(conf["step_price"]),
                positive(conf["step_size"]),
                positive(conf["min_order_size"]),
                (
                    "OPEN"
                    if row.get("active") is True and conf.get("unlocked") is True
                    else "HALTED"
                    if halted
                    else _mode(
                        row.get("market_status", conf.get("status", row.get("status")))
                    )
                ),
                str(row.get("category") or "unknown").lower(),
            )
        )
    return Catalog(result, reconcile_halted_aliases=True)


def parse_decibel_catalog(rows: list[Mapping]) -> Catalog:
    if not isinstance(rows, list):
        raise NativeVenueError("Decibel response is not a market array")
    result = []
    for row in rows:
        product = row.get("asset_type")
        # Older Decibel responses had no product tag. Spot uses a zero
        # max_leverage in the SDK's shared schema; accept a legacy row only
        # when that field positively distinguishes it as a perpetual.
        if product != "perp" and not (
            product is None
            and row.get("max_leverage") is not None
            and decimal(row["max_leverage"]) > 0
        ):
            continue
        name = row["market_name"]
        pd = integer(row["px_decimals"], 0, 18)
        sd = integer(row["sz_decimals"], 0, 18)
        result.append(
            Market(
                aptos_address(row["market_addr"]),
                name,
                base_symbol(name, frozenset({"USD", "USDC"})),
                positive(row["tick_size"]).scaleb(-pd),
                positive(row["lot_size"]).scaleb(-sd),
                positive(row["min_size"]).scaleb(-sd),
                _mode(row["mode"]),
                str(row.get("category") or "unknown").lower(),
                pd,
                sd,
            )
        )
    return Catalog(result)
