from __future__ import annotations

_EXCHANGE_ALIASES = {
    "binance": "binance",
    "binance_futures": "binance",
    "binance_usdtm": "binance",
    "binance_linear": "binance",
    "binance_spot": "binance",
    "bybit": "bybit_linear",
    "bybit_linear": "bybit_linear",
    "bybit_futures": "bybit_linear",
    "bybit_spot": "bybit_spot",
    "bitget": "bitget",
    "bitget_futures": "bitget",
    "bitget_usdtm": "bitget",
    "bitget_linear": "bitget",
    "bitget_spot": "bitget_spot",
    "gate": "gateio",
    "gateio": "gateio",
    "gateio_futures": "gateio",
    "gateio_usdtm": "gateio",
    "gateio_linear": "gateio",
    "gateio_spot": "gateio_spot",
    "bingx": "bingx",
    "bingx_futures": "bingx",
    "bingx_usdtm": "bingx",
    "bingx_linear": "bingx",
    "bingx_spot": "bingx_spot",
    "okx": "okx",
    "okx_futures": "okx",
    "okx_usdtm": "okx",
    "okx_linear": "okx",
    "okx_spot": "okx_spot",
    "weex": "weex",
    "weex_futures": "weex",
    "weex_usdtm": "weex",
    "weex_linear": "weex",
    "weex_spot": "weex_spot",
    "hyperliquid": "hyperliquid",
    "hyperliquid_futures": "hyperliquid",
    "hyperliquid_swap": "hyperliquid",
    "hyperliquid_linear": "hyperliquid",
    "hyperliquid_spot": "hyperliquid_spot",
    "hl": "hyperliquid",
    "hl_futures": "hyperliquid",
    "hl_swap": "hyperliquid",
    "hl_spot": "hyperliquid_spot",
    "risex_futures": "risex",
    "risex_swap": "risex",
    "decibel_futures": "decibel",
    "decibel_swap": "decibel",
}


def normalize_exchange_id(exchange: str | None) -> str:
    raw = (exchange or "binance").strip().lower()

    # Check for testnet suffix
    if raw.endswith("_testnet"):
        base = raw.replace("_testnet", "")
        normalized_base = _EXCHANGE_ALIASES.get(base, base)
        return f"{normalized_base}_testnet"

    return _EXCHANGE_ALIASES.get(raw, raw)


def supported_exchange_ids() -> tuple[str, ...]:
    return (
        "binance",
        "bybit",
        "gateio",
        "okx",
        "bitget",
        "kucoin",
        "bingx",
        "weex",
        "hyperliquid",
    )


def is_binance_exchange(exchange: str | None) -> bool:
    return normalize_exchange_id(exchange).startswith("binance")


def exchange_settings_key(exchange: str | None) -> str:
    # Keep native owner, signer and builder fee configuration independent on
    # the two chains. Preserve the historical CEX keys.
    normalized = normalize_exchange_id(exchange)
    if normalized.removesuffix("_testnet") in {"risex", "decibel"}:
        return normalized
    return normalized.replace("_testnet", "")
