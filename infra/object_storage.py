"""Streaming object storage shared by archives, artifacts and ingestion."""

import os
from contextlib import AbstractContextManager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import BinaryIO, Protocol


@dataclass(frozen=True)
class ObjectRead:
    stream: BinaryIO
    size: int


class ObjectStore(Protocol):
    scheme: str

    def open(self, bucket: str, key: str) -> AbstractContextManager[ObjectRead]: ...

    def upload(self, bucket: str, key: str, file: Path) -> None: ...

    def delete(self, bucket: str, key: str) -> None: ...

    def download_url(
        self, bucket: str, key: str, filename: str, expires: int
    ) -> str: ...


@lru_cache(maxsize=1)
def store_for(scheme: str) -> ObjectStore:
    if scheme == "s3":
        from infra.aws.storage import S3ObjectStore

        return S3ObjectStore()
    if scheme == "enterprise":
        from infra.enterprise import EnterpriseClient
        from infra.enterprise_storage import EnterpriseObjectStore

        client = EnterpriseClient.from_env(objects=True)
        delete_token = os.getenv("HUB_ENTERPRISE_OBJECT_DELETE_TOKEN")
        delete_client = (
            EnterpriseClient(client.origin, client.deployment, delete_token)
            if delete_token
            else None
        )
        return EnterpriseObjectStore(client, delete_client=delete_client)
    raise ValueError("Unsupported cloud object storage scheme")


def configured_store() -> ObjectStore:
    return store_for(os.getenv("CLOUD_STORAGE_SCHEME", "s3"))


def copy_object(obj: ObjectRead, destination: Path) -> None:
    remaining = obj.size
    try:
        with destination.open("wb") as output:
            while remaining:
                chunk = obj.stream.read(min(remaining, 1024 * 1024))
                if not chunk:
                    raise OSError("Incomplete object download")
                output.write(chunk)
                remaining -= len(chunk)
    except Exception:
        destination.unlink(missing_ok=True)
        raise
