"""Versioned object grants. Object payloads travel outside the control plane."""

from contextlib import contextmanager
from urllib.request import Request

from infra.enterprise import InfrastructureError, checked_url
from infra.object_storage import ObjectRead


class EnterpriseObjectStore:
    scheme = "enterprise"

    def __init__(self, client, *, delete_client=None):
        self.client = client
        self.delete_client = delete_client

    def _grant(self, operation, bucket, key, expires, **options):
        result = self.client.request(
            "objects/grant",
            operation=operation,
            bucket=bucket,
            key=key,
            expires=expires,
            **options,
        )
        url = result["url"]
        checked_url(url)
        return url

    def size(self, bucket, key):
        result = self.client.request(
            "objects/grant", operation="size", bucket=bucket, key=key, expires=120
        )
        size = result.get("size")
        if type(size) is not int or size < 0:
            raise InfrastructureError("Invalid object length")
        return size

    def job_url(self, operation, bucket, key, ttl, *, size=None):
        options = (
            {"content_length": size, "write_once": True} if operation == "write" else {}
        )
        return self._grant(operation, bucket, key, ttl, **options)

    @contextmanager
    def open(self, bucket, key):
        url = self._grant("read", bucket, key, 120)
        try:
            response = self.client.opener.open(Request(url), timeout=20)
        except OSError:
            raise InfrastructureError("Object read failed") from None
        with response:
            size = int(response.headers["Content-Length"])
            if size < 0:
                raise InfrastructureError("Invalid object length")
            yield ObjectRead(response, size)

    def upload(self, bucket, key, file):
        size = file.stat().st_size
        url = self._grant("write", bucket, key, 300, content_length=size)
        with file.open("rb") as stream:
            request = Request(
                url, data=stream, method="PUT", headers={"Content-Length": str(size)}
            )
            try:
                with self.client.opener.open(request, timeout=60) as response:
                    if response.status not in {200, 201, 204}:
                        raise InfrastructureError(
                            "Object write acknowledgement missing"
                        )
            except OSError:
                raise InfrastructureError("Object write outcome is uncertain") from None

    def delete(self, bucket, key):
        if self.delete_client is None:
            raise InfrastructureError(
                "Object deletion requires separate Hub credentials"
            )
        result = self.delete_client.request("objects/delete", bucket=bucket, key=key)
        if result.get("accepted") is not True:
            raise InfrastructureError("Object deletion outcome is uncertain")

    def download_url(self, bucket, key, filename, expires):
        return self._grant("download", bucket, key, expires, filename=filename)
