"""Optional, versioned history partitions for short-lived research workers."""

import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import Lock

import pandas as pd

from infra.object_storage import ObjectStore, configured_store, copy_object
from infra.history_layout import active_history_version, load_layout

_archive_lock = Lock()
_archive = None


def supports_archive(timeframe):
    return bool(re.fullmatch(r"[1-9][0-9]*[mhdw]", timeframe))


class CandleArchive:
    def __init__(self, store: ObjectStore, bucket, prefix, version, scratch, max_bytes):
        if version is not None and not re.fullmatch(r"[a-zA-Z0-9_-]+", version):
            raise ValueError("Set a version for the cloud candle archive")
        self.store = store
        self.bucket = bucket
        self.root = prefix.strip("/")
        self.version = version
        self.prefix = "/".join(filter(None, (self.root, version)))
        self.layout = None
        self.scratch = Path(scratch)
        self.max_bytes = max_bytes
        self.bytes_written = 0
        self.cache = {}
        self.lock = Lock()

    @classmethod
    def for_job(cls, store, scratch, max_bytes):
        """Use logical keys with an already authorized job storage adapter."""
        return cls(store, None, "", None, scratch, max_bytes)

    def partition(self, key):
        with self.lock:
            if key in self.cache:
                return self.cache[key]
            physical_key = key
            if self.version and self.version.startswith("overlay-"):
                if not key.startswith(self.prefix + "/"):
                    raise ValueError("Invalid history partition key")
                if self.layout is None:
                    self.layout = load_layout(
                        self.store, self.bucket, self.root, self.version
                    )
                relative = key.removeprefix(self.prefix + "/")
                physical_key = "/".join(
                    filter(
                        None,
                        (
                            self.root,
                            self.layout["partitions"].get(
                                relative, self.layout["base"]
                            ),
                            relative,
                        ),
                    )
                )
            with self.store.open(self.bucket, physical_key) as obj:
                expected = obj.size
                if not 0 < expected <= self.max_bytes - self.bytes_written:
                    raise ValueError("Cloud candle scratch limit exceeded")
                suffix = "".join(Path(key).suffixes)
                destination = self.scratch / f"{len(self.cache)}{suffix}"
                copy_object(obj, destination)
            self.cache[key] = destination
            self.bytes_written += expected
            return destination

    def read_klines(self, local_path, start, end):
        # Use the same market/symbol/timeframe path as the local parquet loader.
        exchange, market, symbol, filename = local_path.parts[-4:]
        if not re.fullmatch(r"kline_[1-9][0-9]*[mhdw]\.parquet", filename):
            raise ValueError("Unsupported cloud candle timeframe")
        return self.read_days(exchange, market, symbol, Path(filename).stem, start, end)

    def read_days(self, exchange, market, symbol, series, start, end):
        if exchange != "binance" or market not in {"futures", "spot"}:
            raise ValueError("Invalid cloud history market")
        if not re.fullmatch(r"[A-Z0-9_-]+", symbol):
            raise ValueError("Invalid cloud history symbol")
        if not re.fullmatch(
            r"(?:kline_[1-9][0-9]*[mhdw]|klines_1s|open_interest|aggTrade|bookDepth)",
            series,
        ):
            raise ValueError("Invalid cloud history series")
        frames = []
        for day in pd.date_range(start.date(), end.date(), freq="D"):
            relative = f"{exchange}/{market}/{symbol}/{series}/{day:%Y-%m-%d}.parquet"
            path = self.partition("/".join(filter(None, (self.prefix, relative))))
            frame = pd.read_parquet(path)
            if not isinstance(frame.index, pd.DatetimeIndex):
                raise ValueError("Cloud history must have a datetime index")
            frame.index = pd.to_datetime(frame.index, utc=True)
            frames.append(frame.loc[(frame.index >= start) & (frame.index <= end)])
        if not frames:
            return pd.DataFrame()
        frame = pd.concat(frames)
        # Trades and depth can share timestamps. Preserve those rows.
        if series.startswith("kline_") or series in {"klines_1s", "open_interest"}:
            frame = frame[~frame.index.duplicated(keep="last")]
        return frame.sort_index()


def use_job_archive(store, scratch, max_bytes):
    global _archive
    with _archive_lock:
        _archive = CandleArchive.for_job(store, scratch, max_bytes)


def get_archive():
    global _archive

    with _archive_lock:
        if _archive is None and os.getenv("CLOUD_HISTORY_BUCKET") == "job-scope":
            raise RuntimeError("No authorized history archive in this worker process")
        if _archive is None:
            cap = int(os.getenv("CLOUD_HISTORY_MAX_MIB", "64"))
            if not 1 <= cap <= 8192:
                raise ValueError("Invalid cloud history scratch limit")
            scratch = TemporaryDirectory(prefix="depthsight-history-")
            _archive = CandleArchive(
                configured_store(),
                os.environ["CLOUD_HISTORY_BUCKET"],
                os.getenv("CLOUD_HISTORY_PREFIX", ""),
                os.environ["CLOUD_HISTORY_VERSION"],
                scratch.name,
                cap * 1024 * 1024,
            )
            _archive.scratch_directory = scratch
    return _archive


def read_cloud_klines(local_path, start, end):
    return get_archive().read_klines(local_path, start, end)


def read_cloud_history(symbol, market, series, start, end):
    return get_archive().read_days(
        "binance", market, symbol.upper(), series, start, end
    )


def cloud_history_catalog():
    if os.getenv("HUB_HISTORY_AUTO_PUBLISH") == "true":
        from infra.history_layout import read_json

        store = configured_store()
        version = active_history_version(store)
        prefix = os.getenv("CLOUD_HISTORY_PREFIX", "history").strip("/")
        return read_json(
            store,
            os.environ["CLOUD_HISTORY_BUCKET"],
            f"{prefix}/{version}/catalog.json",
            2 * 1024**2,
        )
    archive = get_archive()
    with archive.store.open(
        archive.bucket, "/".join(filter(None, (archive.prefix, "catalog.json")))
    ) as obj:
        if obj.size > 2 * 1024 * 1024:
            raise ValueError("Cloud history catalog exceeds 2 MiB")
        return json.load(obj.stream)


def read_inspector_history(symbol, start, end):
    if not start or not end:
        entry = next(
            (
                item
                for item in cloud_history_catalog()
                if item["symbol"] == symbol.upper()
            ),
            {},
        )
        coverage = entry.get("klines_1m", {})
        start, end = (
            start or coverage.get("start_date"),
            end or coverage.get("end_date"),
        )
    if not start or not end:
        raise ValueError(f"No candle date range for {symbol}")
    start = pd.to_datetime(start, utc=True)
    stop = pd.to_datetime(end, utc=True)
    if len(end) == 10:
        stop += pd.Timedelta(days=1) - pd.Timedelta(microseconds=1)
    return read_cloud_history(symbol, "futures", "kline_1m", start, stop)


def archived_l2(path):
    parts = path.parts[-6:]
    key = "/".join(parts)
    if not re.fullmatch(
        r"binance/[A-Z0-9_-]+/[0-9]{4}/[0-9]{2}/[0-9]{2}/[0-9]{2}-00-00\.bin\.zst", key
    ):
        raise ValueError("Invalid L2 archive key")
    archive = get_archive()
    return archive.partition("/".join(filter(None, (archive.prefix, "L2_data", key))))


def archived_confirmation_model(setting="CLOUD_CONFIRMATION_MODEL_FILE"):
    if os.getenv("CLOUD_HISTORY_BUCKET") == "job-scope":
        key = (
            "model/oracle"
            if setting == "CLOUD_SIMULATION_ORACLE_FILE"
            else "model/confirmation"
        )
        return get_archive().partition(key)
    name = os.getenv(setting, "")
    if not re.fullmatch(r"[a-zA-Z0-9_-]+\.(?:joblib|pkl)", name):
        raise ValueError(
            "Configure a trusted confirmation model for cloud precision backtests."
        )
    archive = get_archive()
    return archive.partition(f"{archive.prefix}/models/{name}")
