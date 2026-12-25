"""Prepare a versioned history archive locally, without uploading it."""

import argparse
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from shutil import copytree

import pandas as pd


def export_klines(
    source, destination, version, *, l2_tree=None, date_range=None, only_partitions=None
):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", version):
        raise ValueError("Use letters, digits, underscore or hyphen in the version")
    if not source.is_dir():
        raise ValueError("The source history directory does not exist")
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / version
    if target.exists():
        raise FileExistsError(target)
    partitions = 0
    catalog = {}
    collections = (
        {path.rsplit("/", 1)[0] for path in only_partitions}
        if only_partitions is not None
        else None
    )
    with TemporaryDirectory(prefix=".klines-", dir=destination) as working_dir:
        staged = Path(working_dir) / version
        staged.mkdir()
        for path in source.glob("binance/*/*/**/*.parquet"):
            relative = path.relative_to(source)
            if len(relative.parts) == 4 and re.fullmatch(
                r"(?:kline_[1-9][0-9]*[mhdw]|open_interest)\.parquet", path.name
            ):
                collection = relative.with_suffix("")
            elif len(relative.parts) > 4 and relative.parts[3] in {
                "aggTrade",
                "bookDepth",
                "klines_1s",
            }:
                collection = Path(*relative.parts[:4])
            else:
                continue
            if collections is not None and collection.as_posix() not in collections:
                continue
            frame = pd.read_parquet(path)
            if not isinstance(frame.index, pd.DatetimeIndex):
                raise ValueError(
                    f"Expected a datetime index in {path.relative_to(source)}"
                )
            frame.index = pd.to_datetime(frame.index, utc=True)
            if date_range:
                first, last = (pd.Timestamp(day, tz="UTC") for day in date_range)
                frame = frame[
                    (frame.index >= first) & (frame.index < last + pd.Timedelta(days=1))
                ]
            if collection.name not in {"aggTrade", "bookDepth"}:
                frame = frame[~frame.index.duplicated(keep="last")]
            frame = frame.sort_index()
            if frame.empty:
                continue
            exchange, market, symbol, series = collection.parts
            if exchange == "binance" and market == "futures":
                entry = catalog.setdefault(
                    symbol, {"symbol": symbol, "timeframes": [], "has_depth": False}
                )
                if series == "bookDepth":
                    entry["has_depth"] = True
                if series.startswith("kline_"):
                    entry["timeframes"].append(series.removeprefix("kline_"))
                if series == "kline_1m":
                    entry["klines_1m"] = {
                        "start_date": frame.index[0].isoformat(),
                        "end_date": frame.index[-1].isoformat(),
                        "size_mb": round(path.stat().st_size / 1024**2, 2),
                    }
            directory = staged / collection
            directory.mkdir(parents=True, exist_ok=True)
            for day, rows in frame.groupby(frame.index.normalize()):
                partition = directory / f"{day:%Y-%m-%d}.parquet"
                if only_partitions is not None and (
                    partition.relative_to(staged).as_posix() not in only_partitions
                ):
                    continue
                if partition.exists():
                    rows = pd.concat([pd.read_parquet(partition), rows]).sort_index()
                rows.to_parquet(partition, index=True)
                partitions += 1
        if not partitions and only_partitions is None:
            raise ValueError("No candle partitions found")
        if l2_tree is not None:
            copytree(l2_tree / "binance", staged / "L2_data" / "binance")
        (staged / "catalog.json").write_text(
            json.dumps(list(catalog.values())), encoding="utf-8"
        )
        staged.rename(target)
    return partitions


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("version")
    parser.add_argument("--l2-tree", type=Path)
    args = parser.parse_args()
    print(
        f"Prepared {export_klines(args.source, args.destination, args.version, l2_tree=args.l2_tree)} partitions."
    )
