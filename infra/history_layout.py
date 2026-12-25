"""Resolve immutable history overlays without replicating an existing archive."""

import json
import os
import re

MAX_LAYOUT_BYTES = 4 * 1024 * 1024
VERSION = re.compile(r"[A-Za-z0-9_-]{1,80}")
DAILY_PATH = re.compile(
    r"binance/futures/[A-Z0-9]{2,24}/"
    r"(?:kline_[1-9][0-9]*[mhdw]|klines_1s|open_interest|aggTrade|bookDepth)/"
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.parquet"
)

ACTIVE_CATALOGUE = "active.json"


def active_history_version(store=None):
    version = os.environ["CLOUD_HISTORY_VERSION"]
    if os.getenv("HUB_HISTORY_AUTO_PUBLISH") != "true":
        return version
    if store is None:
        from infra.aws.storage import S3ObjectStore

        store = S3ObjectStore()
    bucket = os.environ["CLOUD_HISTORY_BUCKET"]
    prefix = os.getenv("CLOUD_HISTORY_PREFIX", "history").strip("/")
    active = read_json(store, bucket, f"{prefix}/{ACTIVE_CATALOGUE}", 4096)
    version = active["version"]
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise ValueError("Invalid active history version")
    return version


def read_json(store, bucket, key, limit=MAX_LAYOUT_BYTES):
    with store.open(bucket, key) as obj:
        if not 0 < obj.size <= limit:
            raise ValueError("History metadata exceeds the configured size bound")
        return json.load(obj.stream)


def load_layout(store, bucket, prefix, version):
    if not VERSION.fullmatch(version):
        raise ValueError("Invalid history version")
    if not version.startswith("overlay-"):
        return {"base": version, "partitions": {}}
    key = "/".join(filter(None, (prefix, version, "layout.json")))
    layout = read_json(store, bucket, key)
    base, partitions = layout["base"], layout["partitions"]
    if (
        not VERSION.fullmatch(base)
        or base.startswith("overlay-")
        or not isinstance(partitions, dict)
    ):
        raise ValueError("Invalid history overlay layout")
    if any(
        not DAILY_PATH.fullmatch(path) or not VERSION.fullmatch(origin)
        for path, origin in partitions.items()
    ):
        raise ValueError("Invalid history overlay partition")
    return layout
