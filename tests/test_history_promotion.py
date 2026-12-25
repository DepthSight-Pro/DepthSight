import io
from base64 import b64encode
from hashlib import sha256

import pytest

from bot_module.cloud_history import CandleArchive
from infra.aws.history_promotion import (
    encode,
    inspect_version,
    merge_catalogue,
    promote,
    publish_and_activate,
    validate_candidate,
)
from infra.aws.storage import S3ObjectStore


class MemoryS3:
    def __init__(self):
        self.objects = {}
        self.copies = []

    def head_bucket(self, *, Bucket, ExpectedBucketOwner):
        assert (
            Bucket in {"history", "staging"} and ExpectedBucketOwner == "123456789012"
        )

    def get_object(self, *, Bucket, Key, **_):
        data, _ = self.objects[Bucket, Key]
        return {
            "Body": io.BytesIO(data),
            "ContentLength": len(data),
            "ETag": f'"{sha256(data).hexdigest()}"',
        }

    def head_object(self, *, Bucket, Key, ExpectedBucketOwner, ChecksumMode=None):
        self.head_bucket(Bucket=Bucket, ExpectedBucketOwner=ExpectedBucketOwner)
        data, metadata = self.objects[Bucket, Key]
        return {
            "ETag": f'"{sha256(data).hexdigest()}"',
            "ContentLength": len(data),
            "Metadata": metadata,
            **(
                {"ChecksumSHA256": b64encode(sha256(data).digest()).decode("ascii")}
                if ChecksumMode == "ENABLED"
                else {}
            ),
        }

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch=None, IfMatch=None, **_):
        if IfMatch is None:
            self.put(Bucket, Key, Body, IfNoneMatch, {})
        else:
            self.require(self.get_object(Bucket=Bucket, Key=Key)["ETag"] == IfMatch)
            self.objects[Bucket, Key] = (Body, {})

    def copy_object(
        self,
        *,
        Bucket,
        Key,
        CopySource,
        ExpectedSourceBucketOwner,
        CopySourceIfMatch,
        IfNoneMatch,
        Metadata,
        **_,
    ):
        source = self.head_object(
            **CopySource, ExpectedBucketOwner=ExpectedSourceBucketOwner
        )
        self.require(source["ETag"] == CopySourceIfMatch)
        self.put(
            Bucket,
            Key,
            self.objects[CopySource["Bucket"], CopySource["Key"]][0],
            IfNoneMatch,
            Metadata,
        )
        self.copies.append(Key)

    def put(self, bucket, key, data, if_none, metadata):
        assert if_none == "*"
        self.require((bucket, key) not in self.objects)
        self.objects[bucket, key] = (data, metadata)

    @staticmethod
    def require(result):
        if not result:
            from botocore.exceptions import ClientError

            raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 412}}, "mock")


def catalog(day):
    return [
        {
            "symbol": "BTCUSDT",
            "timeframes": ["1m"],
            "klines_1m": {"start_date": day, "end_date": day},
        }
    ]


def test_full_catalogue_gap_fill_is_validated_at_worker_completion():
    symbols = [f"TEST{i}USDT" for i in range(35)]
    day = "2026-12-02"
    objects = dict.fromkeys(
        (f"binance/futures/{symbol}/kline_1m/{day}.parquet" for symbol in symbols), 100
    )
    request = {
        "start_date": day,
        "end_date": day,
        "symbols": symbols,
        "data_types": ["klines"],
        "timeframes": ["1m"],
        "missing_partitions": list(objects),
    }
    manifest = {"request": request, "objects": objects}
    assert validate_candidate(manifest) == objects

    with pytest.raises(ValueError, match="differs from the requested gaps"):
        validate_candidate({**manifest, "objects": dict(list(objects.items())[1:])})


def test_history_promotion_reads_only_copied_partitions_and_replays_safely(tmp_path):
    candidate = "c" * 32
    folder = f"candidates/{candidate}"
    series = "binance/futures/BTCUSDT/kline_1m"
    new = f"{series}/2026-12-02.parquet"
    old = f"{series}/2026-12-01.parquet"
    request = {
        "start_date": "2026-12-02",
        "end_date": "2026-12-02",
        "symbols": ["BTCUSDT"],
        "data_types": ["klines"],
        "timeframes": ["1m"],
    }
    store = MemoryS3()
    store.objects.update(
        {
            ("history", "history/base/catalog.json"): (
                encode(catalog("2026-12-01")),
                {},
            ),
            ("history", f"history/base/{old}"): (b"inherited", {}),
            ("history", "history/base/models/model.bin"): (b"model", {}),
            ("staging", f"{folder}/catalog.json"): (encode(catalog("2026-12-02")), {}),
            ("staging", f"{folder}/candidate.json"): (
                encode(
                    {
                        "objects": {new: 3},
                        "request": request,
                        "sha256": {
                            new: b64encode(sha256(b"new").digest()).decode("ascii")
                        },
                    }
                ),
                {},
            ),
            ("staging", f"{folder}/{new}"): (b"new", {}),
        }
    )
    args = (store, "123456789012", "staging", "history", "history", "base", candidate)
    pointer = ("history", "history/active.json")
    store.objects[pointer] = (encode({"version": "base"}), {})
    store.objects["staging", f"{folder}/{new}"] = (b"bad", {})
    with pytest.raises(ValueError, match="checksum changed"):
        publish_and_activate(*args)
    assert store.objects[pointer][0] == encode({"version": "base"})
    assert not store.copies
    store.objects["staging", f"{folder}/{new}"] = (b"new", {})
    plan = promote(*args)
    with pytest.raises(ValueError, match="plan changed"):
        promote(*args, apply_digest="stale")
    assert not store.copies
    applied = promote(*args, apply_digest=plan["digest"])
    assert promote(*args, apply_digest=plan["digest"]) == applied
    version = applied["version"]
    assert publish_and_activate(*args) == version
    assert publish_and_activate(*args) == version
    assert store.objects[pointer][0] == encode(
        {"version": version, "previous": "base", "candidate": candidate}
    )
    with pytest.raises(ValueError, match="changed before"):
        publish_and_activate(*args[:-1], "d" * 32)
    assert store.copies == [f"history/{version}/{new}"]
    inspected = inspect_version(
        store, "123456789012", "history", "history", version, [old, new]
    )
    assert inspected["retain_versions"] == ["base", version]
    assert inspected["verified_samples"] == [
        {"path": old, "version": "base", "bytes": 9},
        {"path": new, "version": version, "bytes": 3},
    ]
    with pytest.raises(ValueError, match="Invalid historical partition"):
        inspect_version(
            store, "123456789012", "history", "history", version, ["../other"]
        )
    archive = CandleArchive(
        S3ObjectStore(store), "history", "history", version, tmp_path, 128
    )
    assert archive.partition(f"history/{version}/{new}").read_bytes() == b"new"
    assert archive.partition(f"history/{version}/{old}").read_bytes() == b"inherited"
    assert (
        archive.partition(f"history/{version}/models/model.bin").read_bytes()
        == b"model"
    )


def test_catalogue_rejects_a_gap():
    with pytest.raises(ValueError, match="history gap"):
        merge_catalogue(catalog("2026-12-01"), catalog("2026-12-03"))
