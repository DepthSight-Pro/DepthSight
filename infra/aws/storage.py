"""S3 implementation of the shared object store."""

from contextlib import contextmanager
from base64 import b64encode
from functools import cached_property
from hashlib import file_digest

from infra.object_storage import ObjectRead


class S3ObjectStore:
    scheme = "s3"

    def __init__(self, client=None):
        self._client = client

    @cached_property
    def client(self):
        if self._client is not None:
            return self._client
        import boto3
        from botocore.config import Config

        return boto3.client(
            "s3",
            config=Config(signature_version="s3v4", connect_timeout=3, read_timeout=20),
        )

    @contextmanager
    def open(self, bucket, key):
        response = self.client.get_object(Bucket=bucket, Key=key)
        with response["Body"] as body:
            yield ObjectRead(body, response["ContentLength"])

    def size(self, bucket, key):
        return self.client.head_object(Bucket=bucket, Key=key)["ContentLength"]

    def job_url(self, operation, bucket, key, ttl, *, size=None):
        params = {"Bucket": bucket, "Key": key}
        if operation == "write":
            params.update(ContentLength=size, IfNoneMatch="*")
        return self.client.generate_presigned_url(
            {"read": "get_object", "write": "put_object"}[operation],
            Params=params,
            ExpiresIn=ttl,
        )

    def upload(self, bucket, key, file):
        self.client.upload_file(str(file), bucket, key)

    def upload_with_sha256(self, bucket, key, file):
        with file.open("rb") as stream:
            checksum = b64encode(file_digest(stream, "sha256").digest()).decode("ascii")
            stream.seek(0)
            self.client.put_object(
                Bucket=bucket,
                Key=key,
                Body=stream,
                ContentLength=file.stat().st_size,
                ChecksumSHA256=checksum,
                IfNoneMatch="*",
            )
        return checksum

    def delete(self, bucket, key):
        self.client.delete_object(Bucket=bucket, Key=key)

    def download_url(self, bucket, key, filename, expires):
        return self.client.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": bucket,
                "Key": key,
                "ResponseContentDisposition": f'attachment; filename="{filename}"',
                "ResponseContentType": "application/json",
                "ResponseCacheControl": "private, no-store",
            },
            ExpiresIn=expires,
        )
