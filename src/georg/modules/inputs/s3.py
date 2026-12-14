# SPDX-License-Identifier: AGPL-3.0-only
"""`InputSource` for recordings uploaded to an S3 bucket, e.g. by a church's uploader.

Under `prefix` (default "incoming/") the bucket holds one key prefix ("folder") per
service, named like "2026-12-20" (see `georg.service_folders`). Every object in a
folder whose name ends in a video extension is one part of the recording, ordered by
key name; other objects are companion documents (`hints["documents"]`). A folder is
reported only once it is complete: with `require_marker` (the default) it must contain
the done-marker object (`_complete`) written after every part, and no part may be newer
than the marker; without it, every part must be unchanged for `stable_minutes`.

Parts are handed to the pipeline as `RemoteMedia` (`fetch_media`): ffmpeg streams each
part through a presigned GET URL and only the extracted audio lands on disk. The
presigned URL lifetime is `presign_expiry_seconds` (default 48 hours); the expiry is
checked when each HTTP request starts, and the range proxy re-requests ranges over the
life of a job, so the expiry must cover the longest job, not just the fetch.

Credentials come from the default AWS chain (on AWS, the EC2 instance role); `region`
and `endpoint_url` are optional, the latter for S3-compatible storage. Georg never
deletes uploads: the bucket's lifecycle rule expires them after the retention period.
"""

import logging
import os
import re
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from georg.core.checks import CheckResult
from georg.core.config import NamedModuleConfig
from georg.core.errors import ConfigError, ModuleError, SourceNotReadyError
from georg.core.types import MediaInput, RemoteMedia, SourceItem, SourcePart
from georg.service_folders import check_date_format, folder_date, pattern_prefix

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

TYPE_NAME = "s3"
_UNSAFE = re.compile(r"[^A-Za-z0-9._ -]+")

log = logging.getLogger(__name__)


class S3InputOptions(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    bucket: str = Field(min_length=1)
    """The ingest bucket, e.g. "georg-ingest-123456789012-us-east-2"."""
    prefix: str = "incoming/"
    """Key prefix holding one "folder" (key prefix) per service."""
    region: str | None = None
    endpoint_url: str | None = None
    """For S3-compatible storage; omit for AWS S3."""
    folder_pattern: str = "????-??-??*"
    """Shell-style pattern for service folder names."""
    date_format: str = "%Y-%m-%d"
    """`strptime` format of the date that follows the pattern's literal prefix."""
    video_extensions: tuple[str, ...] = ("mp4", "mkv", "mov", "m4v")
    done_marker: str = "_complete"
    """Zero-byte object an uploader writes last, once every part is uploaded."""
    require_marker: bool = True
    """When false, folders are complete once every part is stable for stable_minutes."""
    stable_minutes: float = Field(default=10, ge=0)
    """Fallback completeness check for uploaders that cannot write the marker."""
    presign_expiry_seconds: int = Field(default=48 * 3600, gt=0, le=7 * 24 * 3600)
    """Lifetime of each part's presigned GET URL; must cover the longest job."""

    @field_validator("video_extensions")
    @classmethod
    def _extensions(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = tuple(e.lower().lstrip(".") for e in value if e.strip("."))
        if not cleaned:
            raise ValueError("at least one video extension is required")
        return cleaned

    @field_validator("date_format")
    @classmethod
    def _date_format(cls, value: str) -> str:
        return check_date_format(value)

    @field_validator("prefix")
    @classmethod
    def _prefix(cls, value: str) -> str:
        if value and not value.endswith("/"):
            raise ValueError("prefix must end with '/'")
        return value

    @field_validator("done_marker")
    @classmethod
    def _done_marker(cls, value: str) -> str:
        if not value.strip() or "/" in value:
            raise ValueError("done_marker must be a non-empty object name without '/'")
        return value

    @property
    def name_prefix(self) -> str:
        """The folder pattern's literal part before its first wildcard."""
        return pattern_prefix(self.folder_pattern)


def _utc(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _part(obj: Mapping[str, Any], key: str) -> SourcePart:
    etag = str(obj.get("ETag", "")).strip('"') or None
    return SourcePart(
        ref=key,
        name=PurePath(key).name,
        size=int(obj.get("Size", 0)),
        checksum=etag,
        modified_at=_utc(obj["LastModified"]) if obj.get("LastModified") else None,
    )


class _NoHeaders:
    """Presigned URLs carry their credentials in the query, so no headers are needed."""

    def __call__(self, *, force_refresh: bool = False) -> Mapping[str, str]:
        return {}


def local_name(index: int, part: SourcePart) -> str:
    """A collision-free, filesystem-safe local name that keeps the part order visible."""
    base = _UNSAFE.sub("_", PurePath(part.name).name).strip(" .") or "part"
    return f"{index:02d}-{base}"


class S3Input:
    """`InputSource` of type "s3"."""

    def __init__(
        self,
        config: NamedModuleConfig,
        *,
        client: "S3Client | None" = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        try:
            self.options = S3InputOptions.model_validate(config.options)
        except ValidationError as exc:
            raise ConfigError(f"input {config.name!r}: {exc}") from exc
        self.name = config.name
        if client is None:
            import boto3

            client = boto3.client(
                "s3", region_name=self.options.region, endpoint_url=self.options.endpoint_url
            )
        self._s3 = client
        self._clock = clock

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> "S3Input":
        """Build from bare options, as `georg.pipeline.registry.build_input` does."""
        return cls(NamedModuleConfig(name=TYPE_NAME, type=TYPE_NAME, options=dict(options)))

    def check(self) -> CheckResult:
        """Head the bucket and list one page of the ingest prefix (read-only)."""
        import botocore.exceptions

        try:
            self._s3.head_bucket(Bucket=self.options.bucket)
            self._s3.list_objects_v2(
                Bucket=self.options.bucket, Prefix=self.options.prefix, MaxKeys=1
            )
        except (botocore.exceptions.BotoCoreError, botocore.exceptions.ClientError) as exc:
            return CheckResult(False, f"reading the bucket failed: {exc}")
        return CheckResult(True, f"bucket {self.options.bucket!r} readable.")

    def _list(self, prefix: str) -> list[dict[str, Any]]:
        objects: list[Any] = []
        token: str | None = None
        while True:
            kwargs: dict[str, Any] = {
                "Bucket": self.options.bucket,
                "Prefix": prefix,
            }
            if token:
                kwargs["ContinuationToken"] = token
            page = self._s3.list_objects_v2(**kwargs)
            objects.extend(page.get("Contents", []))
            if not page.get("IsTruncated"):
                return objects
            token = page.get("NextContinuationToken")

    def _folders(self) -> list[str]:
        """Names of the folders (key prefixes) directly under the ingest prefix."""
        names: list[str] = []
        token: str | None = None
        while True:
            kwargs: dict[str, Any] = {
                "Bucket": self.options.bucket,
                "Prefix": self.options.prefix,
                "Delimiter": "/",
            }
            if token:
                kwargs["ContinuationToken"] = token
            page = self._s3.list_objects_v2(**kwargs)
            for entry in page.get("CommonPrefixes", []):
                key_prefix = entry["Prefix"]
                name = key_prefix[len(self.options.prefix) :].rstrip("/")
                if name:
                    names.append(name)
            if not page.get("IsTruncated"):
                return names
            token = page.get("NextContinuationToken")

    def discover(self, since: datetime | None) -> Iterator[SourceItem]:
        import fnmatch

        found: list[tuple[date, str]] = []
        for name in self._folders():
            if not fnmatch.fnmatchcase(name, self.options.folder_pattern):
                continue
            service_date = folder_date(name, self.options.name_prefix, self.options.date_format)
            if service_date is None:
                log.warning(
                    "s3: service folder %r has no %s date; skipping", name, self.options.date_format
                )
                continue
            if since is not None and service_date < since.date():
                continue
            found.append((service_date, name))
        for service_date, name in sorted(found):
            item = self._item(name, service_date)
            if item is not None:
                yield item

    def _folder_key(self, folder: str) -> str:
        return f"{self.options.prefix}{folder}/"

    def _item(self, folder: str, service_date: date) -> SourceItem | None:
        objects = self._list(self._folder_key(folder))
        marker_key = self._folder_key(folder) + self.options.done_marker
        marker = next((o for o in objects if o["Key"] == marker_key), None)
        files = [o for o in objects if o["Key"] != marker_key and not o["Key"].endswith("/")]
        videos = sorted(
            (o for o in files if self._is_video(o["Key"])),
            key=lambda o: o["Key"],
        )
        if not videos:
            log.info("s3: %r has no video yet", folder)
            return None
        if self.options.require_marker:
            if marker is None:
                log.info("s3: %r has no %s marker yet", folder, self.options.done_marker)
                return None
            marker_time = _utc(marker["LastModified"])
            newer = [o["Key"] for o in videos if _utc(o["LastModified"]) > marker_time]
            if newer:
                log.info("s3: %r has parts newer than its marker: %s", folder, ", ".join(newer))
                return None
        else:
            now = self._clock()
            stable_before = now - timedelta(minutes=self.options.stable_minutes)
            unstable = [o["Key"] for o in videos if _utc(o["LastModified"]) > stable_before]
            if unstable:
                log.info("s3: %r still uploading: %s", folder, ", ".join(unstable))
                return None
        documents = sorted(PurePath(o["Key"]).name for o in files if not self._is_video(o["Key"]))
        parts = tuple(_part(o, o["Key"]) for o in videos)
        recorded = min((p.modified_at for p in parts if p.modified_at), default=None)
        return SourceItem(
            source_type=TYPE_NAME,
            source_ref=f"s3://{self.options.bucket}/{self._folder_key(folder)}",
            parts=parts,
            title=folder,
            service_date=service_date,
            recorded_at=recorded,
            url=f"https://s3.console.aws.amazon.com/s3/buckets/{self.options.bucket}?prefix={self._folder_key(folder)}",
            hints={"documents": documents, "folder_name": folder},
        )

    def _is_video(self, key: str) -> bool:
        suffix = PurePath(key).suffix.lower().lstrip(".")
        return suffix in self.options.video_extensions

    def _check_unchanged(self, part: SourcePart) -> None:
        import botocore.exceptions

        try:
            head = self._s3.head_object(Bucket=self.options.bucket, Key=part.ref)
        except botocore.exceptions.ClientError as exc:
            raise SourceNotReadyError(f"s3 part {part.name!r} no longer exists: {exc}") from exc
        current_size = int(head.get("ContentLength", 0))
        current_etag = str(head.get("ETag", "")).strip('"')
        changed = []
        if part.size is not None and current_size != part.size:
            changed.append("size")
        if part.checksum is not None and current_etag != part.checksum:
            changed.append("etag")
        if changed:
            raise SourceNotReadyError(
                f"s3 part {part.name!r} changed since discovery ({', '.join(changed)})"
            )

    def _presigned_url(self, key: str) -> str:
        return str(
            self._s3.generate_presigned_url(
                "get_object",
                Params={"Bucket": self.options.bucket, "Key": key},
                ExpiresIn=self.options.presign_expiry_seconds,
            )
        )

    def fetch_media(self, item: SourceItem, dest_dir: Path) -> list[MediaInput]:
        """Return `RemoteMedia` for each part; ffmpeg streams them from S3."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        media: list[MediaInput] = []
        for index, part in enumerate(item.parts, start=1):
            self._check_unchanged(part)
            media.append(
                RemoteMedia(
                    url=self._presigned_url(part.ref),
                    name=local_name(index, part),
                    key=f"s3\0{self.options.bucket}\0{part.ref}\0{part.size}\0{part.checksum}",
                    headers=_NoHeaders(),
                    size=part.size,
                )
            )
        return media

    def fetch(self, item: SourceItem, dest_dir: Path) -> list[Path]:
        """Download every part; `fetch_media` is preferred so nothing lands on disk."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        paths = []
        for index, part in enumerate(item.parts, start=1):
            self._check_unchanged(part)
            final = dest_dir / local_name(index, part)
            if final.exists() and part.size is not None and final.stat().st_size == part.size:
                paths.append(final)
                continue
            partial = final.with_name(f".{final.name}.partial")
            try:
                self._s3.download_file(self.options.bucket, part.ref, str(partial))
                if part.size is not None and partial.stat().st_size != part.size:
                    raise ModuleError(
                        f"s3 part {part.name!r}: downloaded {partial.stat().st_size} bytes, "
                        f"expected {part.size}",
                        retryable=True,
                    )
                os.replace(partial, final)
            finally:
                partial.unlink(missing_ok=True)
            paths.append(final)
        return paths

    def fetch_document(self, item: SourceItem, name: str, dest_dir: Path) -> Path | None:
        """Download a companion document from the service folder into `dest_dir`.

        The local name includes the object's ETag, so an unchanged document is
        downloaded once.
        """
        import botocore.exceptions

        if PurePath(name).name != name:
            return None
        prefix = item.source_ref.removeprefix(f"s3://{self.options.bucket}/")
        key = prefix + name
        try:
            head = self._s3.head_object(Bucket=self.options.bucket, Key=key)
        except botocore.exceptions.ClientError:
            return None
        etag = str(head.get("ETag", "")).strip('"')
        final = dest_dir / _UNSAFE.sub("_", f"{etag}-{name}")
        if final.exists() and final.stat().st_size == int(head.get("ContentLength", -1)):
            return final
        dest_dir.mkdir(parents=True, exist_ok=True)
        partial = final.with_name(f".{final.name}.partial")
        try:
            self._s3.download_file(self.options.bucket, key, str(partial))
            os.replace(partial, final)
        finally:
            partial.unlink(missing_ok=True)
        return final
