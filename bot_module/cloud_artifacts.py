"""Owner-scoped storage for artifacts produced by disposable compute workers."""

import json
import os
import re
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from infra.object_storage import configured_store, copy_object, store_for

OBJECT_RESULT_MARKER = "_depthsight_result_object_v1"


def is_cloud_artifact(location):
    return isinstance(location, str) and "://" in location


def bucket_config():
    bucket = os.getenv("CLOUD_ARTIFACT_BUCKET")
    if not bucket:
        raise ValueError("Configure CLOUD_ARTIFACT_BUCKET for cloud Model Lab jobs.")
    return bucket, os.getenv("CLOUD_ARTIFACT_PREFIX", "artifacts").strip("/")


def owner_prefix(prefix, user_id):
    return f"{prefix}/{int(user_id)}/" if prefix else f"{int(user_id)}/"


def save_artifact(file, user_id, run_id, kind):
    file = Path(file)
    allowed = {
        "dataset": {".parquet"},
        "model": {".pkl", ".joblib"},
        "report": {".json", ".csv"},
        "result": {".json"},
    }
    if file.suffix not in allowed[kind] or not re.fullmatch(
        r"[a-zA-Z0-9_-]+", str(run_id)
    ):
        raise ValueError("Invalid cloud artifact name")
    bucket, prefix = bucket_config()
    key = f"{owner_prefix(prefix, user_id)}{run_id}/{kind}{file.suffix}"
    artifact_scheme = os.getenv("CLOUD_ARTIFACT_STORAGE_SCHEME")
    store = store_for(artifact_scheme) if artifact_scheme else configured_store()
    store.upload(bucket, key, file)
    return f"{store.scheme}://{bucket}/{key}"


def artifact_key(reference, user_id):
    bucket, prefix = bucket_config()
    target = urlsplit(reference)
    store_for(target.scheme)
    key = target.path.lstrip("/")
    owner = owner_prefix(prefix, user_id)
    suffix = key.removeprefix(owner)
    if (
        target.netloc != bucket
        or target.query
        or target.fragment
        or not key.startswith(owner)
        or not re.fullmatch(
            r"[a-zA-Z0-9_-]+/(?:dataset\.parquet|model\.(?:pkl|joblib)|report\.(?:json|csv)|result\.json)",
            suffix,
        )
    ):
        raise ValueError("Invalid cloud artifact reference")
    return bucket, key


def archive_result(result, user_id, task_id, *, minimum_bytes=0):
    from api.crud import _sanitize_json_payload

    max_bytes = 128 * 1024**2
    with TemporaryDirectory(prefix="depthsight-result-") as tmp:
        path = Path(tmp) / "result.json"
        with path.open("wb") as file:
            for piece in json.JSONEncoder(allow_nan=False).iterencode(
                _sanitize_json_payload(result)
            ):
                data = piece.encode()
                if file.tell() + len(data) > max_bytes:
                    raise ValueError("Result archive exceeds 128 MiB")
                file.write(data)
            if file.tell() < minimum_bytes:
                return None
        return save_artifact(path, user_id, task_id, "result")


def result_download_url(reference, user_id, task_id, expires):
    bucket, key = artifact_key(reference, user_id)
    _, prefix = bucket_config()
    if (
        not re.fullmatch(r"[a-zA-Z0-9_-]+", task_id)
        or key != f"{owner_prefix(prefix, user_id)}{task_id}/result.json"
    ):
        raise ValueError("Cloud artifact belongs to another result")
    return store_for(urlsplit(reference).scheme).download_url(
        bucket, key, f"depthsight-{task_id}.json", expires
    )


def read_result(reference, user_id, task_id):
    _, key = artifact_key(reference, user_id)
    _, prefix = bucket_config()
    if key != f"{owner_prefix(prefix, user_id)}{task_id}/result.json":
        raise ValueError("Cloud artifact belongs to another result")
    with open_artifact(reference, user_id, max_bytes=128 * 1024**2) as path:
        with path.open(encoding="utf-8") as stream:
            return json.load(stream)


@contextmanager
def open_artifact(location, user_id, max_bytes=8 * 1024**3):
    if not is_cloud_artifact(location):
        yield Path(location)
        return
    bucket, key = artifact_key(location, user_id)
    store = store_for(urlsplit(location).scheme)
    with (
        store.open(bucket, key) as obj,
        TemporaryDirectory(prefix="depthsight-artifact-") as tmp,
    ):
        if not 0 < obj.size <= max_bytes:
            raise ValueError("Cloud artifact exceeds the job's download limit")
        path = Path(tmp) / Path(key).name
        copy_object(obj, path)
        yield path


def delete_artifact(location, user_id):
    if is_cloud_artifact(location):
        bucket, key = artifact_key(location, user_id)
        store_for(urlsplit(location).scheme).delete(bucket, key)
    else:
        Path(location).unlink(missing_ok=True)
