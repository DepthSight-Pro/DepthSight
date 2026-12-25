"""Transport for a finite worker with a job token and signed object grants."""

from contextlib import contextmanager
import json
from urllib.request import ProxyHandler, Request, build_opener

from infra.enterprise import RejectRedirects, checked_url
from infra.object_storage import ObjectRead


class JobWorkerClient:
    def __init__(self, origin, purpose, task_id, ref, token):
        checked_url(origin)
        self.opener = build_opener(ProxyHandler({}), RejectRedirects())
        self.endpoint = f"{origin.rstrip('/')}/api/internal/v1/{purpose}/{task_id}"
        self.authorization = f"Bearer {token}"
        self.ref = ref

    def call(self, operation, **payload):
        request = Request(
            f"{self.endpoint}/{operation}",
            data=json.dumps({**payload, "ref": self.ref}).encode(),
            headers={
                "Authorization": self.authorization,
                "Content-Type": "application/json",
                "User-Agent": "DepthSight-Worker/1.0 (+https://app.depthsight.pro)",
            },
        )
        with self.opener.open(
            request,
            timeout=135 if operation in {"ai", "complete", "claim", "trial"} else 12,
        ) as response:
            return json.load(response)

    def open(self, _bucket, key):
        return self.read_object(key)

    @contextmanager
    def read_object(self, key):
        url = self.call("read", key=key)["url"]
        checked_url(url)
        with self.opener.open(Request(url), timeout=30) as response:
            yield ObjectRead(response, int(response.headers["Content-Length"]))

    def write_object(self, key, file, *, checksum=None):
        size = file.stat().st_size
        grant = {"key": key, "size": size}
        headers = {"Content-Length": str(size), "If-None-Match": "*"}
        if checksum is not None:
            grant["checksum"] = checksum
            headers["X-Amz-Checksum-SHA256"] = checksum
        url = self.call("write", **grant)["url"]
        checked_url(url)
        with file.open("rb") as stream:
            request = Request(
                url,
                data=stream,
                method="PUT",
                headers=headers,
            )
            with self.opener.open(request, timeout=300):
                pass
