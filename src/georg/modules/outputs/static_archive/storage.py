# SPDX-License-Identifier: AGPL-3.0-only
"""Injectable object-store and CDN-invalidation protocols for the static archive.

The module depends only on these narrow protocols, so tests use in-memory fakes and
non-AWS installations plug in any S3-compatible store. The boto3 adapters are the
production defaults; boto3 is already a runtime dependency of Georg for the S3 input.
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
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

    def put_file(
        self,
        key: str,
        path: Path,
        *,
        content_type: str,
        cache_control: str,
        content_disposition: str | None = None,
    ) -> None:
        """Stream one local file into an object without loading it into memory."""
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


class WriteBoundaryError(ValueError):
    """A mutating object-store call attempted to leave Georg's managed keyspace."""


MANAGED_ROOT_OBJECTS = frozenset(
    {"index.html", "feed.xml", "catalog.json", "latest.json", "sitemap.xml", "robots.txt"}
)
MANAGED_KEY_PREFIXES = (
    "_meta/",
    "assets/",
    "sermons/",
    "preachers/",
    "series/",  # legacy generations are still inside the managed cleanup boundary
    "occasions/",
    "years/",
    "scripture/",
    "topics/",
    "search/",
    "phone/",
    "share/",
    "embed/",
    "connection-probe-",
)


def is_managed_archive_key(relative_key: str) -> bool:
    """Whether a prefix-relative key belongs to the archive's enumerable keyspace."""
    if not relative_key or relative_key.endswith("/"):
        return False
    segments = relative_key.split("/")
    if any(segment in ("", ".", "..") for segment in segments):
        return False
    return relative_key in MANAGED_ROOT_OBJECTS or any(
        relative_key.startswith(prefix) for prefix in MANAGED_KEY_PREFIXES
    )


class ScopedObjectStore:
    """`ObjectStore` wrapper making the managed write boundary structural.

    Reads pass through unchanged (legacy import may read individual foreign objects in
    a later PR). Every write or delete must be strictly below `prefix` and within the
    archive's managed keyspace; violations raise before reaching the backing store.
    """

    def __init__(self, store: ObjectStore, prefix: str) -> None:
        self._store = store
        self._prefix = prefix

    def _check_mutation(self, key: str, operation: str) -> None:
        if not key or key.startswith("/"):
            raise WriteBoundaryError(f"{operation} rejected for malformed object key {key!r}")
        if not key.startswith(self._prefix):
            raise WriteBoundaryError(
                f"{operation} rejected: object key {key!r} is outside the configured "
                f"prefix {self._prefix!r}"
            )
        relative = key[len(self._prefix) :]
        if not is_managed_archive_key(relative):
            raise WriteBoundaryError(
                f"{operation} rejected: object key {key!r} is outside Georg's managed "
                "archive keyspace"
            )

    def put(self, key: str, data: bytes, *, content_type: str, cache_control: str) -> None:
        self._check_mutation(key, "put")
        self._store.put(key, data, content_type=content_type, cache_control=cache_control)

    def put_file(
        self,
        key: str,
        path: Path,
        *,
        content_type: str,
        cache_control: str,
        content_disposition: str | None = None,
    ) -> None:
        self._check_mutation(key, "put_file")
        self._store.put_file(
            key,
            path,
            content_type=content_type,
            cache_control=cache_control,
            content_disposition=content_disposition,
        )

    def get(self, key: str) -> bytes | None:
        return self._store.get(key)

    def head(self, key: str) -> StoredObject | None:
        return self._store.head(key)

    def list_keys(self, prefix: str, max_keys: int | None = None) -> list[str]:
        return self._store.list_keys(prefix, max_keys)

    def delete(self, key: str) -> None:
        self._check_mutation(key, "delete")
        self._store.delete(key)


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

    def put_file(
        self,
        key: str,
        path: Path,
        *,
        content_type: str,
        cache_control: str,
        content_disposition: str | None = None,
    ) -> None:
        import hashlib

        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        extra_args: dict[str, str | dict[str, str]] = {
            "ContentType": content_type,
            "CacheControl": cache_control,
            "Metadata": {"sha256": digest.hexdigest()},
        }
        if content_disposition is not None:
            extra_args["ContentDisposition"] = content_disposition
        self._client.upload_file(
            str(path),
            self._bucket,
            key,
            ExtraArgs=extra_args,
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
        region_name="auto" if provider == "r2" else region,
        endpoint_url=endpoint_url,
        aws_access_key_id=access_key_id if auth_mode == "access_key" else None,
        aws_secret_access_key=secret_access_key if auth_mode == "access_key" else None,
        config=config,
    )
    return Boto3ObjectStore(client, bucket)


def default_invalidator(region: str | None) -> Boto3Invalidator:
    import boto3

    return Boto3Invalidator(boto3.client("cloudfront", region_name=region))
