"""Prepare and apply an immutable history version from a published candidate."""

from datetime import date, timedelta
import hashlib
import json
import re

from botocore.exceptions import ClientError

from infra.aws.storage import S3ObjectStore
from infra.history_incremental import (
    ALLOW_ARCHIVE_GAPS,
    ARCHIVE_GAPS,
    MAX_AUTO_PARTITIONS,
    missing_partitions,
    partition_day,
    required_archive_inputs,
    required_series,
    scoped_partitions,
)
from infra.history_pipeline import MAX_CATCH_UP_SYMBOLS, MAX_PIPELINE_SYMBOLS
from infra.history_layout import (
    ACTIVE_CATALOGUE,
    DAILY_PATH,
    MAX_LAYOUT_BYTES,
    VERSION,
    load_layout,
    read_json,
)


def encode(doc):
    return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()


def publish_and_activate(
    client, account, staging, history, prefix, base, candidate, *, expected_request=None
):
    key = f"{prefix}/{ACTIVE_CATALOGUE}"
    current = client.get_object(Bucket=history, Key=key, ExpectedBucketOwner=account)
    with current["Body"] as body:
        if not 0 < current["ContentLength"] <= 4096:
            raise ValueError("Invalid active catalogue size")
        active = json.load(body)
    if active.get("candidate") == candidate:
        return active["version"]
    if active["version"] != base:
        raise ValueError("The active catalogue changed before publication")
    plan = promote(
        client,
        account,
        staging,
        history,
        prefix,
        base,
        candidate,
        expected_request=expected_request,
    )
    if not plan["objects"]:
        return base  # A verified all-404 candidate is not an active S3 release.
    release = promote(
        client,
        account,
        staging,
        history,
        prefix,
        base,
        candidate,
        apply_digest=plan["digest"],
        expected_request=expected_request,
    )
    version = release["version"]
    try:
        client.put_object(
            Bucket=history,
            Key=key,
            ExpectedBucketOwner=account,
            ContentType="application/json",
            IfMatch=current["ETag"],
            Body=encode({"version": version, "previous": base, "candidate": candidate}),
        )
    except ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] not in {409, 412}:
            raise
        raise ValueError("The active catalogue changed during publication") from exc
    return version


def validate_candidate(manifest):
    req = manifest["request"]
    objects = manifest["objects"]
    partial = req.get(ALLOW_ARCHIVE_GAPS) is True
    if (
        not isinstance(objects, dict)
        or not (0 if partial else 1) <= len(objects) <= 5000
        or any(
            not isinstance(path, str)
            or not DAILY_PATH.fullmatch(path)
            or type(size) is not int
            or not 0 < size < 5_000_000_000
            for path, size in objects.items()
        )
    ):
        raise ValueError("Invalid history candidate manifest")
    start, end = (
        date.fromisoformat(req["start_date"]),
        date.fromisoformat(req["end_date"]),
    )
    if not 0 <= (end - start).days < 31:
        raise ValueError("Invalid candidate date range")
    required = required_series(req)
    symbols = req["symbols"]
    max_symbols = (
        MAX_CATCH_UP_SYMBOLS if "missing_partitions" in req else MAX_PIPELINE_SYMBOLS
    )
    if not 1 <= len(symbols) <= max_symbols:
        raise ValueError("Invalid candidate symbol count")
    for symbol in symbols:
        if not re.fullmatch(r"[A-Z0-9]{2,24}", symbol):
            raise ValueError("Invalid candidate symbol")
    if partial:
        validate_partial_scope(manifest, start, end)
        return objects
    if ARCHIVE_GAPS in manifest:
        raise ValueError("Archive omissions are not authorized for this job")
    for path in objects:
        _, _, symbol, _, filename = path.split("/")
        if (
            symbol not in symbols
            or not start <= date.fromisoformat(filename[:10]) <= end
        ):
            raise ValueError(f"Object is outside the requested history range: {path}")
    if "missing_partitions" in req:
        valid = set(missing_partitions(req, start, end, set()))
        if set(objects) != set(req["missing_partitions"]) or not set(objects) <= valid:
            raise ValueError("Incremental candidate differs from the requested gaps")
        return objects
    for symbol in symbols:
        for i in range((end - start).days + 1):
            for series in required:
                path = f"binance/futures/{symbol}/{series}/{start + timedelta(days=i)}.parquet"
                if path not in objects:
                    raise ValueError(f"Candidate is missing {path}")
    return objects


def path_set(values):
    if not isinstance(values, list) or any(
        not isinstance(path, str) for path in values
    ):
        raise ValueError("Invalid requested partition list")
    paths = set(values)
    if len(paths) != len(values):
        raise ValueError("Duplicate partition in the candidate request")
    return paths


def validate_partial_scope(manifest, start, end):
    req = manifest["request"]
    if req.get("auto_publish") is not True or req.get("enrich_only"):
        raise ValueError(
            "Archive omissions are only allowed for admitted catch-up jobs"
        )
    scope = scoped_partitions(req, start, end)
    requested = path_set(req.get("missing_partitions"))
    deferred = path_set(req.get("deferred_partitions", []))
    objects, gaps = set(manifest["objects"]), manifest.get(ARCHIVE_GAPS)
    if (
        not 1 <= len(requested) <= MAX_AUTO_PARTITIONS
        or requested & deferred
        or not (requested | deferred) <= scope
        or not isinstance(gaps, dict)
        or objects & gaps.keys()
        or objects | gaps.keys() != requested
    ):
        raise ValueError("Partial candidate does not account for every admitted gap")
    for path, source in gaps.items():
        if not isinstance(source, str) or source not in required_archive_inputs(
            req, path
        ):
            raise ValueError("Unrelated archive 404 evidence in candidate")


def candidate_checksums(manifest, objects, *, required=False):
    checksums = manifest.get("sha256")
    if checksums is None and not required:
        return {}
    if (
        not isinstance(checksums, dict)
        or set(checksums) != set(objects)
        or any(
            not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9+/]{43}=", value)
            for value in checksums.values()
        )
    ):
        raise ValueError("Candidate must contain one SHA-256 checksum per partition")
    return checksums


def merge_catalogue(base, candidate):
    symbols = {entry["symbol"]: dict(entry) for entry in base}
    for entry in candidate:
        previous = symbols.get(entry["symbol"], {})
        previous_window = previous.get("klines_1m")
        new_window = entry.get("klines_1m")
        window = new_window or previous_window
        if previous_window and new_window:
            left, right = sorted(
                (previous_window, new_window), key=lambda item: item["start_date"]
            )
            if date.fromisoformat(right["start_date"][:10]) > date.fromisoformat(
                left["end_date"][:10]
            ) + timedelta(days=1):
                raise ValueError(
                    f"Candidate leaves a history gap for {entry['symbol']}"
                )
            window = {
                "start_date": left["start_date"],
                "end_date": max(previous_window["end_date"], new_window["end_date"]),
                "size_mb": max(
                    previous_window.get("size_mb", 0), new_window.get("size_mb", 0)
                ),
            }
        combined = {
            **previous,
            **entry,
            "timeframes": sorted(
                set(previous.get("timeframes", ())) | set(entry.get("timeframes", ()))
            ),
            "has_depth": previous.get("has_depth", False)
            or entry.get("has_depth", False),
        }
        if window:
            combined["klines_1m"] = window
        symbols[entry["symbol"]] = combined
    return list(symbols.values())


def merge_partition_catalogue(base, layout, objects):
    """Derive availability from actually copied keys, not the worker's catalogue."""
    symbols = {entry["symbol"]: dict(entry) for entry in base}
    changed = {}
    for path in sorted(objects):
        _, _, symbol, series, _ = path.split("/")
        entry = symbols.setdefault(symbol, {"symbol": symbol, "timeframes": []})
        if series.startswith("kline_"):
            entry["timeframes"] = sorted(
                set(entry.get("timeframes", ())) | {series.removeprefix("kline_")}
            )
        flag = {
            "bookDepth": "has_depth",
            "open_interest": "has_oi",
            "klines_1s": "has_klines_1s",
            "aggTrade": "has_aggtrades",
        }.get(series)
        if flag:
            entry[flag] = True
        if series == "kline_1m":
            changed.setdefault(symbol, set()).add(partition_day(path))
    # Previously published days beyond a hole become contiguous when it is filled.
    for path in layout["partitions"]:
        _, _, symbol, series, _ = path.split("/")
        if series == "kline_1m" and symbol in changed:
            changed[symbol].add(partition_day(path))
    one = timedelta(days=1)
    for symbol, days in changed.items():
        entry = symbols[symbol]
        previous = entry.get("klines_1m", {})
        first = (
            date.fromisoformat(previous["start_date"][:10]) if previous else min(days)
        )
        last = date.fromisoformat(previous["end_date"][:10]) if previous else first
        start, end = first, last
        while start - one in days:
            start -= one
        while end + one in days:
            end += one
        entry["klines_1m"] = {
            **previous,
            "start_date": previous["start_date"]
            if previous and start == first
            else f"{start}T00:00:00+00:00",
            "end_date": previous["end_date"]
            if previous and end == last
            else f"{end}T23:59:00+00:00",
        }
    return list(symbols.values())


def require_unoccupied(client, account, history, key):
    try:
        item = client.head_object(Bucket=history, Key=key, ExpectedBucketOwner=account)
    except ClientError as exc:
        if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 404:
            raise
    else:
        if item["ContentLength"] > 0:
            raise ValueError(f"Candidate would replace an existing partition: {key}")


def inspect_version(client, account, history, prefix, version, paths):
    """Read only metadata for the selected release and all overlay source versions."""
    client.head_bucket(Bucket=history, ExpectedBucketOwner=account)
    store = S3ObjectStore(client)
    layout = load_layout(store, history, prefix, version)
    required = {version, layout["base"], *layout["partitions"].values()}
    for origin in sorted(required):
        client.head_object(
            Bucket=history,
            Key=f"{prefix}/{origin}/catalog.json",
            ExpectedBucketOwner=account,
        )
    objects = []
    for path in sorted(set(paths)):
        if not DAILY_PATH.fullmatch(path):
            raise ValueError(f"Invalid historical partition path: {path}")
        origin = layout["partitions"].get(path, layout["base"])
        item = client.head_object(
            Bucket=history,
            Key=f"{prefix}/{origin}/{path}",
            ExpectedBucketOwner=account,
        )
        if not item["ContentLength"]:
            raise ValueError(f"Empty historical partition: {path}")
        objects.append(
            {"path": path, "version": origin, "bytes": item["ContentLength"]}
        )
    return {
        "version": version,
        "retain_versions": sorted(required),
        "overlay_partitions": len(layout["partitions"]),
        "verified_samples": objects,
    }


def promote(
    client,
    account,
    staging,
    history,
    prefix,
    base,
    candidate,
    *,
    apply_digest=None,
    expected_request=None,
):
    if (
        staging == history
        or not re.fullmatch(r"[a-f0-9]{32}", candidate)
        or not VERSION.fullmatch(base)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", prefix)
    ):
        raise ValueError("Invalid candidate, base version or bucket configuration")
    for bucket in (staging, history):
        client.head_bucket(Bucket=bucket, ExpectedBucketOwner=account)
    store = S3ObjectStore(client)
    source = f"candidates/{candidate}"
    manifest = read_json(store, staging, f"{source}/candidate.json")
    req = manifest["request"]
    partial = req.get(ALLOW_ARCHIVE_GAPS) is True
    if (partial or expected_request is not None) and req != expected_request:
        raise ValueError("The candidate does not match the admitted job")
    if (
        manifest["request"].get("enrich_only")
        and manifest["request"].get("source_version") != base
    ):
        raise ValueError(
            "The enrichment candidate was calculated against a different base"
        )
    objects = validate_candidate(manifest)
    if (
        req.get("delete_aggtrades")
        and "aggTrade" not in required_series(req)
        and any("/aggTrade/" in path for path in objects)
    ):
        raise ValueError("Raw trades were retained because enrichment did not finish")
    checksums = candidate_checksums(manifest, objects, required=True)
    base_catalog = read_json(
        store, history, f"{prefix}/{base}/catalog.json", 2 * 1024**2
    )
    layout = load_layout(store, history, prefix, base)
    catalog = (
        merge_partition_catalogue(base_catalog, layout, objects)
        if partial
        else merge_catalogue(
            base_catalog,
            read_json(store, staging, f"{source}/catalog.json", 2 * 1024**2),
        )
    )
    if "missing_partitions" in req:
        if req.get("base_version") != base:
            raise ValueError(
                "The incremental candidate was prepared against another version"
            )
        first, last = (
            date.fromisoformat(req["start_date"]),
            date.fromisoformat(req["end_date"]),
        )
        if partial:
            rest = sorted(
                scoped_partitions(req, first, last)
                - set(req["missing_partitions"])
                - set(req.get("deferred_partitions", []))
            )
            for path in objects:
                origin = layout["partitions"].get(path, layout["base"])
                require_unoccupied(
                    client, account, history, f"{prefix}/{origin}/{path}"
                )
        else:
            rest = missing_partitions(req, first, last, set(objects))
        for path in rest:
            origin = layout["partitions"].get(path, layout["base"])
            item = client.head_object(
                Bucket=history,
                Key=f"{prefix}/{origin}/{path}",
                ExpectedBucketOwner=account,
            )
            if not item["ContentLength"]:
                raise ValueError(f"The base archive does not cover {path}")
    found = {}
    for path, size in sorted(objects.items()):
        item = client.head_object(
            Bucket=staging,
            Key=f"{source}/{path}",
            ExpectedBucketOwner=account,
            ChecksumMode="ENABLED",
        )
        if item["ContentLength"] != size:
            raise ValueError(f"Candidate size changed for {path}")
        if item.get("ChecksumSHA256") != checksums[path]:
            raise ValueError(f"Candidate checksum changed for {path}")
        found[path] = item["ETag"]
    plan = {
        "source": candidate,
        "base": base,
        "objects": found,
        "sha256": checksums,
        "layout": layout,
        "catalog": catalog,
        **({ARCHIVE_GAPS: manifest[ARCHIVE_GAPS]} if partial else {}),
    }
    digest = hashlib.sha256(encode(plan)).hexdigest()
    version = f"overlay-{digest[:32]}"
    root = f"{prefix}/{version}"
    summary = {
        "digest": digest,
        "version": version,
        "objects": len(found),
        "bytes": sum(objects.values()),
    }
    updated_layout = {
        **layout,
        "partitions": {**layout["partitions"], **dict.fromkeys(found, version)},
    }
    layout_data, catalog_data = encode(updated_layout), encode(catalog)
    if len(layout_data) > MAX_LAYOUT_BYTES or len(catalog_data) > 2 * 1024**2:
        raise ValueError(
            "History metadata is full. Prepare a compacted archive before promoting."
        )
    if apply_digest is None:
        return summary
    if digest != apply_digest:
        raise ValueError("The promotion plan changed. Run preview again.")
    for path, etag in found.items():
        try:
            client.copy_object(
                Bucket=history,
                Key=f"{root}/{path}",
                ExpectedBucketOwner=account,
                CopySource={"Bucket": staging, "Key": f"{source}/{path}"},
                ExpectedSourceBucketOwner=account,
                CopySourceIfMatch=etag,
                IfNoneMatch="*",
                MetadataDirective="REPLACE",
                Metadata={"depthsight-source": etag.strip('"')},
                ChecksumAlgorithm="SHA256",
            )
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                raise
        copied = client.head_object(
            Bucket=history,
            Key=f"{root}/{path}",
            ExpectedBucketOwner=account,
            ChecksumMode="ENABLED",
        )
        if (
            copied["Metadata"].get("depthsight-source") != etag.strip('"')
            or copied["ContentLength"] != objects[path]
            or copied.get("ChecksumSHA256") != checksums[path]
        ):
            raise ValueError(f"Published partition differs for {path}")
    for name, payload in (("layout.json", layout_data), ("catalog.json", catalog_data)):
        try:
            client.put_object(
                Bucket=history,
                Key=f"{root}/{name}",
                Body=payload,
                ContentType="application/json",
                IfNoneMatch="*",
                ExpectedBucketOwner=account,
            )
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                raise
            if encode(read_json(store, history, f"{root}/{name}")) != payload:
                raise ValueError(f"Existing overlay differs for {name}") from exc
    return {**summary, "published": True}
