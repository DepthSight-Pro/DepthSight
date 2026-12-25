"""Build a candidate history version in an isolated compute execution."""

import json
import os
import re
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from infra.object_storage import configured_store
from infra.history_incremental import (
    ALLOW_ARCHIVE_GAPS,
    ARCHIVE_GAPS,
    gap_batches,
    partition_day,
    required_archive_inputs,
    required_series,
)

TASK_NAME = "tasks.stage_history"
MAX_PIPELINE_SYMBOLS = 10
MAX_CATCH_UP_SYMBOLS = 50
DATA_TYPES = {"klines", "aggTrades", "open_interest", "bookDepth"}
TIMEFRAMES = {
    "1m",
    "3m",
    "5m",
    "15m",
    "30m",
    "1h",
    "2h",
    "4h",
    "6h",
    "8h",
    "12h",
    "1d",
    "3d",
    "1w",
}


def staging_bucket():
    bucket = os.getenv("CLOUD_HISTORY_PIPELINE_BUCKET", "").strip()
    if not bucket or bucket == os.getenv("CLOUD_HISTORY_BUCKET", "").strip():
        raise ValueError("Configure a staging bucket separate from active history.")
    return bucket


def candidate_limit_mib():
    value = int(os.getenv("CLOUD_HISTORY_PIPELINE_MAX_MIB", "2048"))
    if not 1 <= value <= 10_240:
        raise ValueError("Invalid maximum size for a history candidate")
    return value


def pipeline_request(params, today, *, max_symbols=MAX_PIPELINE_SYMBOLS):
    symbols = list(
        dict.fromkeys(s.strip().upper() for s in params["symbols"].split(","))
    )
    types = list(dict.fromkeys(s.strip() for s in params["data_types"].split(",")))
    timeframes = list(dict.fromkeys(s.strip() for s in params["timeframes"].split(",")))
    if not 1 <= len(symbols) <= max_symbols or any(
        not re.fullmatch(r"[A-Z0-9]{2,24}", symbol) for symbol in symbols
    ):
        raise ValueError(f"Specify up to {max_symbols} valid Binance symbols.")
    if not set(types) <= DATA_TYPES or not set(timeframes) <= TIMEFRAMES:
        raise ValueError("Unsupported history data type or Binance interval.")
    yesterday = today - timedelta(days=1)
    start = (
        yesterday if params["update_only"] else date.fromisoformat(params["start_date"])
    )
    end = yesterday if params["update_only"] else date.fromisoformat(params["end_date"])
    if end > yesterday or not 0 <= (end - start).days < 31:
        raise ValueError("Specify a completed UTC date range of up to 31 days.")
    if params["enrich_only"] and ((end - start).days >= 7 or len(symbols) > 3):
        raise ValueError(
            "Select up to three symbols and seven days for cloud enrichment."
        )
    return {
        "symbols": symbols,
        "data_types": types,
        "timeframes": timeframes,
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "delete_aggtrades": params["delete_aggtrades"],
        "enrich_only": params["enrich_only"],
    }


def hydrate_enrichment_inputs(base, params, start, end, archive=None):
    import pandas as pd

    from bot_module.cloud_history import get_archive
    from scripts.download_pipeline import get_target_path

    if archive is None:
        archive = get_archive()
        if params["source_version"] != archive.version:
            raise ValueError(
                "The active history version changed. Submit enrichment again."
            )

    def read(symbol, series, first, last):
        stop = pd.Timestamp(last + timedelta(days=1), tz="UTC") - pd.Timedelta(
            microseconds=1
        )
        return archive.read_days(
            "binance", "futures", symbol, series, pd.Timestamp(first, tz="UTC"), stop
        )

    for symbol in params["symbols"]:
        candles = read(symbol, "kline_1m", start, end)
        candles.to_parquet(get_target_path(symbol, "klines", "1m", base_path=base))
        first = start
        while first <= end:
            next_month = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
            last = min(end, next_month - timedelta(days=1))
            trades = read(symbol, "aggTrade", first, last)
            trades.to_parquet(
                get_target_path(
                    symbol, "aggTrades", partition_date=first, base_path=base
                )
            )
            first = next_month


def archive_404_tracker():
    missing = set()

    def record(symbol, data_type, timeframe, day):
        series = {"klines": f"kline_{timeframe}", "aggTrades": "aggTrade"}.get(
            data_type, data_type
        )
        missing.add((symbol, series, day))

    return missing, record


def confirmed_archive_gaps(params, observed):
    gaps = {}
    for path in params["missing_partitions"]:
        symbol = path.split("/")[2]
        absent = sorted(
            series
            for series in required_archive_inputs(params, path)
            if (symbol, series, partition_day(path)) in observed
        )
        if absent:
            gaps[path] = absent[0]
    return gaps


def verify_complete_minute(path, *, enriched):
    """The derived catalogue advertises a whole UTC day only after this check."""
    import pandas as pd

    from scripts.download_pipeline import ENRICHMENT_MARKER_COLUMN

    columns = [ENRICHMENT_MARKER_COLUMN] if enriched else []
    frame = pd.read_parquet(path, columns=columns)
    day = date.fromisoformat(path.stem)
    index = frame.index
    partition = f"{path.parent.parent.name}/{path.name}"
    if not isinstance(index, pd.DatetimeIndex):
        raise ValueError(
            f"Incomplete minute partition: {partition} (not a datetime index)"
        )
    # Pandas 3 can infer seconds for a grid built from a date while Parquet
    # restores microseconds. Index.equals also compares the units. Build the
    # grid at the stored precision: converting the data itself could hide
    # off-grid fractional timestamps.
    grid = pd.date_range(
        pd.Timestamp(day, tz="UTC"), periods=1440, freq="min", unit=index.unit
    )
    if not index.equals(grid):
        raise ValueError(
            f"Incomplete minute partition: {partition} "
            f"(expected 1440 exact UTC minute timestamps, got {len(index)} rows)"
        )
    if enriched and frame[ENRICHMENT_MARKER_COLUMN].isna().any():
        raise ValueError(
            f"Incomplete minute partition: {partition} (missing tape enrichment)"
        )


def batch_sources(params, paths):
    outputs = {path.split("/")[3] for path in paths}
    intervals = [tf for tf in params["timeframes"] if f"kline_{tf}" in outputs]
    enrich = "klines_1s" in outputs or (
        "1m" in intervals and "aggTrades" in params["data_types"]
    )
    types = []
    if intervals or enrich:
        types.append("klines")
    if "aggTrade" in outputs or enrich:
        types.append("aggTrades")
    types.extend(name for name in ("open_interest", "bookDepth") if name in outputs)
    return types, intervals, enrich


def stage_history(task_id, params, report, *, store=None, archive=None):
    from scripts.download_pipeline import run_pipeline
    from scripts.export_cloud_klines import export_klines

    bucket = staging_bucket()
    store = store or configured_store()
    prefix = f"candidates/{task_id}"
    start = date.fromisoformat(params["start_date"])
    end = date.fromisoformat(params["end_date"])
    with TemporaryDirectory(prefix="depthsight-history-") as scratch:
        root = Path(scratch)
        source = root / "source"
        base = source / "binance" / "futures"
        if params.get("enrich_only"):
            report(2, "Loading candle and trade partitions")
            hydrate_enrichment_inputs(base, params, start, end, archive)
        report(5, "Downloading and enriching history")
        missing = params.get("missing_partitions")
        partial = (
            params.get(ALLOW_ARCHIVE_GAPS) is True
            and params.get("auto_publish") is True
            and missing is not None
        )
        observed, record_404 = archive_404_tracker()
        options = {"on_archive_404": record_404} if partial else {}
        batches = (
            (([symbol], first, last) for symbol, first, last in gap_batches(missing))
            if missing is not None
            else [(params["symbols"], start, end)]
        )
        by_symbol = {}
        for key in missing or ():
            by_symbol.setdefault(key.split("/")[2], []).append(
                (partition_day(key), key)
            )
        for symbols, first, last in batches:
            types, intervals = params["data_types"], params["timeframes"]
            warmup = (
                not params.get("enrich_only")
                and {"aggTrades", "klines"} <= set(types)
                and "1m" in intervals
            )
            if partial:
                types, intervals, warmup = batch_sources(
                    params,
                    (key for day, key in by_symbol[symbols[0]] if first <= day <= last),
                )
            if warmup:
                warmup_date = first - timedelta(days=1)
                run_pipeline(
                    symbols=symbols,
                    data_types=["aggTrades"],
                    timeframes=["1m"],
                    start_date_obj=warmup_date,
                    end_date_obj=warmup_date,
                    base_path=base,
                    daily_archives=True,
                    **options,
                )
            run_pipeline(
                symbols=symbols,
                data_types=types,
                timeframes=intervals,
                start_date_obj=first,
                end_date_obj=last,
                enrich_only=params.get("enrich_only", False),
                delete_aggtrades=params["delete_aggtrades"]
                and (not partial or "1m" in intervals),
                base_path=base,
                daily_archives=missing is not None,
                **options,
            )
        report(65, "Preparing UTC partitions")
        gaps = confirmed_archive_gaps(params, observed) if partial else {}
        planned = set(missing) - gaps.keys() if partial else None
        if partial:
            # The approved retry list can include a small number of older days.
            source.mkdir(parents=True, exist_ok=True)
            start = min(partition_day(path) for path in missing)
        partitions = export_klines(
            source,
            root / "export",
            task_id,
            date_range=(start, end),
            **({"only_partitions": planned} if partial else {}),
        )
        candidate = root / "export" / task_id
        if partial:
            # The publisher derives coverage exclusively from verified partitions.
            (candidate / "catalog.json").write_text("[]", encoding="utf-8")
        objects = sorted(path for path in candidate.rglob("*.parquet"))
        if missing is not None:
            expected = planned if partial else set(missing)
            processed_days = {
                (relative.split("/")[2], relative.rsplit("/", 1)[1])
                for relative in expected
            }
            if (
                not partial
                and params["delete_aggtrades"]
                and "aggTrade" not in required_series(params)
                and any(
                    path.parent.name == "aggTrade"
                    and (path.parent.parent.name, path.name) in processed_days
                    for path in objects
                )
            ):
                raise ValueError("Raw trades retained after incomplete enrichment")
            # A batch can warm up from a day covered by the published archive.
            # Keep that raw input out of the candidate without rejecting it.
            objects = [
                path
                for path in objects
                if path.relative_to(candidate).as_posix() in expected
            ]
            if len(objects) != len(expected):
                absent = sorted(
                    expected
                    - {path.relative_to(candidate).as_posix() for path in objects}
                )
                raise ValueError(
                    "Binance archives did not cover every missing partition: "
                    + ", ".join(absent[:8])
                )
            if partial:
                for path in objects:
                    if path.parent.name == "kline_1m":
                        verify_complete_minute(
                            path, enriched="aggTrades" in params["data_types"]
                        )
        size = sum(path.stat().st_size for path in objects)
        max_mib = candidate_limit_mib()
        if size > max_mib * 1024**2 or len(objects) > 5_000:
            raise ValueError(
                "The candidate is too large. Select fewer days or symbols."
            )
        report(80, "Uploading candidate history")
        upload_partition = getattr(store, "upload_with_sha256", store.upload)
        checksums = {}
        for path in objects:
            relative = path.relative_to(candidate).as_posix()
            checksum = upload_partition(bucket, f"{prefix}/{relative}", path)
            if checksum:
                checksums[relative] = checksum
        # No catalogue is visible for a failed upload. A candidate never changes
        # the history version used by live workloads.
        store.upload(bucket, f"{prefix}/catalog.json", candidate / "catalog.json")
        manifest = candidate / "candidate.json"
        manifest.write_text(
            json.dumps(
                {
                    "request": params,
                    "objects": {
                        path.relative_to(candidate).as_posix(): path.stat().st_size
                        for path in objects
                    },
                    **({"sha256": checksums} if checksums or partial else {}),
                    **({ARCHIVE_GAPS: gaps} if partial else {}),
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        store.upload(bucket, f"{prefix}/candidate.json", manifest)
    return {
        "candidate": f"{store.scheme}://{bucket}/{prefix}/",
        "partitions": partitions,
        "objects": len(objects),
        "bytes": size,
        **({ARCHIVE_GAPS: gaps} if partial else {}),
    }
