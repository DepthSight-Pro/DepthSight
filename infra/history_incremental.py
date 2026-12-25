"""Plan bounded gap fills against a pinned catalogue and physical partitions."""

from datetime import date, timedelta
import os

from infra.aws.storage import S3ObjectStore
from infra.history_layout import DAILY_PATH, active_history_version, load_layout


ALLOW_ARCHIVE_GAPS = "allow_archive_gaps"
ARCHIVE_GAPS = "archive_gaps"
MAX_RETRY_PARTITIONS = 100
MAX_AUTO_PARTITIONS = 420


def required_series(request):
    if request.get("enrich_only"):
        return {"kline_1m", "klines_1s"}
    types = request["data_types"]
    required = (
        {f"kline_{tf}" for tf in request["timeframes"] if tf not in {"3d", "1w"}}
        if "klines" in types
        else set()
    )
    required.update(kind for kind in ("open_interest", "bookDepth") if kind in types)
    if "aggTrades" in types:
        if "klines" in types:
            required.update({"kline_1m", "klines_1s"})
        if not request["delete_aggtrades"] or "klines" not in types:
            required.add("aggTrade")
    return required


def missing_partitions(request, first, last, present):
    return sorted(
        path
        for symbol in request["symbols"]
        for series in required_series(request)
        for offset in range((last - first).days + 1)
        if (
            path
            := f"binance/futures/{symbol}/{series}/{first + timedelta(days=offset)}.parquet"
        )
        not in present
    )


def gap_batches(paths):
    days = {}
    for path in paths:
        _, _, symbol, _, filename = path.split("/")
        days.setdefault(symbol, set()).add(date.fromisoformat(filename[:10]))
    for symbol, selected in sorted(days.items()):
        ordered = sorted(selected)
        first = last = ordered[0]
        for day in ordered[1:]:
            if day != last + timedelta(days=1):
                yield symbol, first, last
                first = day
            last = day
        yield symbol, first, last


def partition_day(path):
    return date.fromisoformat(path.rsplit("/", 1)[-1][:-8])


def required_archive_inputs(request, path):
    """Source series that can explain an absent generated partition."""
    series = path.split("/")[3]
    if series == "klines_1s":
        return {"aggTrade"}
    if series == "kline_1m" and "aggTrades" in request["data_types"]:
        return {series, "aggTrade"}
    return {series}


def scoped_partitions(request, first, last):
    planned = set(missing_partitions(request, first, last, set()))
    retries = request.get("retry_partitions", [])
    if (
        not isinstance(retries, list)
        or len(retries) > MAX_RETRY_PARTITIONS
        or any(not is_older_retry(request, path, first) for path in retries)
        or len(retries) != len(set(retries))
    ):
        raise ValueError("Invalid historical retry scope")
    return planned | set(retries)


def is_older_retry(request, path, first):
    if not isinstance(path, str) or not DAILY_PATH.fullmatch(path):
        return False
    _, _, symbol, series, _ = path.split("/")
    return (
        symbol in request["symbols"]
        and series in required_series(request)
        and partition_day(path) < first
    )


def plan_incremental(request, end, *, first=None, store=None, cooldown=(), retries=()):
    if first is None:
        days = int(os.getenv("HUB_PIPELINE_GAP_LOOKBACK_DAYS", "14"))
        first = end - timedelta(days=days - 1)
    if not 0 <= (end - first).days < 31 or request.get("enrich_only"):
        raise ValueError(
            "Incremental history updates require a download window of 1–31 days"
        )
    if set(request["timeframes"]) & {"3d", "1w"} and "klines" in request["data_types"]:
        raise ValueError("Use an explicit window for multi-day candle refreshes")
    if (
        "aggTrades" in request["data_types"]
        and "klines" in request["data_types"]
        and "1m" not in request["timeframes"]
    ):
        raise ValueError(
            "Select 1m candles to generate enriched seconds with aggTrades"
        )
    store = store or S3ObjectStore()
    bucket = os.environ["CLOUD_HISTORY_BUCKET"]
    version = active_history_version(store)
    if not version:
        raise ValueError(
            "Select an approved history version before incremental updates"
        )
    prefix = os.getenv("CLOUD_HISTORY_PREFIX", "history").strip("/")
    layout = load_layout(store, bucket, prefix, version)
    partial = request.get(ALLOW_ARCHIVE_GAPS) is True
    if partial:
        cooldown = set(cooldown)
        retries = sorted(
            {
                path
                for path in retries
                if path not in cooldown and is_older_retry(request, path, first)
            },
            key=lambda path: (partition_day(path), path),
        )[:MAX_RETRY_PARTITIONS]
        request = {**request, "retry_partitions": retries}
    requested = scoped_partitions(request, first, end)
    groups = {}
    for relative in requested:
        origin = layout["partitions"].get(relative, layout["base"])
        absolute = f"{prefix}/{origin}/{relative}"
        groups.setdefault(absolute.rsplit("/", 1)[0] + "/", {})[absolute] = relative
    present = set()
    for collection, keys in groups.items():
        pages = store.client.get_paginator("list_objects_v2").paginate(
            Bucket=bucket,
            Prefix=collection,
            StartAfter=min(keys).removesuffix(".parquet"),
        )
        for page in pages:
            for item in page.get("Contents", []):
                key = item["Key"]
                if key in keys and item["Size"] > 0:
                    present.add(keys[key])
            if page.get("Contents") and page["Contents"][-1]["Key"] > max(keys):
                break
    missing = requested - present
    if partial:
        # Keep today's archives moving even when an old symbol stays incomplete.
        # Cooldown and the finite work cap are plans, never claims of coverage.
        order = sorted(
            missing - cooldown,
            key=lambda path: (partition_day(path) != end, partition_day(path), path),
        )
        selected = set(order[:MAX_AUTO_PARTITIONS])
        request = {**request, "deferred_partitions": sorted(missing - selected)}
        missing = selected
    return {
        **request,
        "start_date": first.isoformat(),
        "end_date": end.isoformat(),
        "base_version": version,
        "missing_partitions": sorted(missing),
    }
