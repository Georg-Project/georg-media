# SPDX-License-Identifier: AGPL-3.0-only
"""Injectable object-store and CDN-invalidation protocols for the static archive.

The module depends only on these narrow protocols, so tests use in-memory fakes and
non-AWS installations plug in any S3-compatible store. The boto3 adapters are the
production defaults; boto3 is already a runtime dependency of Georg for the S3 input.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client


@dataclass(frozen=True)
class StoredObject:
    key: str
    size: int
    sha256: str | None = None
    """Content hash recorded in object metadata at write time, when present."""


class ObjectStore(Protocol):
    """The narrow S3 subset the archive needs. Keys are full bucket keys."""

    def put(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str,
        cache_control: str,
    ) -> None:
        """Atomically write one object."""
        ...

    def get(self, key: str) -> bytes | None:
        """The object's bytes, or None when it does not exist."""
        ...

    def head(self, key: str) -> StoredObject | None:
        """Object metadata, or None when it does not exist."""
        ...

    def list_keys(self, prefix: str, max_keys: int | None = None) -> list[str]:
        """Object keys under `prefix`, optionally bounded for connectivity probes."""
        ...

    def delete(self, key: str) -> None:
        """Delete an object; deleting a missing object is a success."""
        ...


class Invalidator(Protocol):
    """The narrow CloudFront subset the archive needs."""

    def create_invalidation(self, distribution_id: str, paths: list[str]) -> str:
        """Create one batched invalidation; returns the invalidation id."""
        ...


class Boto3ObjectStore:
    """`ObjectStore` over a boto3 S3 client."""

    def __init__(self, client: "S3Client", bucket: str) -> None:
        self._client = client
        self._bucket = bucket

    def put(self, key: str, data: bytes, *, content_type: str, cache_control: str) -> None:
        import hashlib

        self._client.put_object(
            Bucket=self._bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
            CacheControl=cache_control,
            Metadata={"sha256": hashlib.sha256(data).hexdigest()},
        )

    def get(self, key: str) -> bytes | None:
        import botocore.exceptions

        try:
            response = self._client.get_object(Bucket=self._bucket, Key=key)
        except botocore.exceptions.ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                return None
            raise
        body: bytes = response["Body"].read()
        return body

    def head(self, key: str) -> StoredObject | None:
        import botocore.exceptions

        try:
            response = self._client.head_object(Bucket=self._bucket, Key=key)
        except botocore.exceptions.ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404", "NotFound"):
                return None
            raise
        return StoredObject(
            key=key,
            size=int(response.get("ContentLength", 0)),
            sha256=(response.get("Metadata") or {}).get("sha256"),
        )

    def list_keys(self, prefix: str, max_keys: int | None = None) -> list[str]:
        keys: list[str] = []
        token: str | None = None
        while True:
            kwargs: dict[str, object] = {"Bucket": self._bucket, "Prefix": prefix}
            if max_keys is not None:
                kwargs["MaxKeys"] = max_keys
            if token:
                kwargs["ContinuationToken"] = token
            page = self._client.list_objects_v2(**kwargs)  # type: ignore[arg-type]
            keys.extend(str(obj["Key"]) for obj in page.get("Contents", []))
            if max_keys is not None or not page.get("IsTruncated"):
                return keys
            token = page.get("NextContinuationToken")

    def delete(self, key: str) -> None:
        self._client.delete_object(Bucket=self._bucket, Key=key)


class Boto3Invalidator:
    """`Invalidator` over a boto3 CloudFront client."""

    def __init__(self, client: Any, sequence: Callable[[], int] | None = None) -> None:
        import itertools

        self._client = client
        self._counter = sequence or itertools.count(1).__next__

    def create_invalidation(self, distribution_id: str, paths: list[str]) -> str:
        import time

        reference = f"georg-{int(time.time() * 1000)}-{self._counter()}"
        response = self._client.create_invalidation(
            DistributionId=distribution_id,
            InvalidationBatch={
                "Paths": {"Quantity": len(paths), "Items": paths},
                "CallerReference": reference,
            },
        )
        return str(response["Invalidation"]["Id"])


def default_store(
    *,
    bucket: str,
    provider: str = "custom",
    region: str | None,
    endpoint_url: str | None,
    addressing_style: str | None,
    auth_mode: str,
    access_key_id: str | None,
    secret_access_key: str | None,
) -> Boto3ObjectStore:
    import boto3
    from botocore.config import Config

    config_options: dict[str, Any] = {}
    non_aws_endpoint = provider in ("r2", "backblaze", "minio") or bool(endpoint_url)
    if non_aws_endpoint:
        config_options["request_checksum_calculation"] = "when_required"
        config_options["response_checksum_validation"] = "when_required"
    if addressing_style in ("virtual", "path"):
        config_options["s3"] = {"addressing_style": addressing_style}
    config = Config(**config_options) if config_options else None
    client = boto3.client(
        "s3",
        region_name=region or ("auto" if provider == "r2" else None),
        endpoint_url=endpoint_url,
        aws_access_key_id=access_key_id if auth_mode == "access_key" else None,
        aws_secret_access_key=secret_access_key if auth_mode == "access_key" else None,
        config=config,
    )
    return Boto3ObjectStore(client, bucket)


def default_invalidator(region: str | None) -> Boto3Invalidator:
    import boto3

    return Boto3Invalidator(boto3.client("cloudfront", region_name=region))
