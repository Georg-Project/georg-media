# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for the s3 input, with botocore's Stubber instead of a network."""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.stub import Stubber

from georg.core.errors import SourceNotReadyError
from georg.core.types import SourceItem, SourcePart
from georg.modules.inputs.s3 import S3Input

BUCKET = "georg-ingest-test"
NOW = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)


def make_client() -> Any:
    return boto3.client(
        "s3",
        region_name="us-east-2",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )


def _config(options: dict[str, Any]) -> Any:
    from georg.core.config import NamedModuleConfig

    return NamedModuleConfig(name="s3", type="s3", options=options)


def build(client: Any, **options: Any) -> S3Input:
    return S3Input(_config({"bucket": BUCKET, **options}), client=client, clock=lambda: NOW)


def obj(key: str, size: int, modified: datetime, etag: str = "abc123") -> dict[str, Any]:
    return {"Key": key, "Size": size, "LastModified": modified, "ETag": f'"{etag}"'}


FOLDER = "incoming/SPX 12.20.26/"
PART1 = FOLDER + "part1.mp4"
PART2 = FOLDER + "part2.mp4"
MARKER = FOLDER + "_complete"
BULLETIN = FOLDER + "bulletin.pdf"
OLD = NOW - timedelta(hours=5)


def stub_folders(stub: Stubber, names: list[str]) -> None:
    stub.add_response(
        "list_objects_v2",
        {"CommonPrefixes": [{"Prefix": f"incoming/{n}/"} for n in names], "IsTruncated": False},
        {"Bucket": BUCKET, "Prefix": "incoming/", "Delimiter": "/"},
    )


def stub_objects(stub: Stubber, objects: list[dict[str, Any]]) -> None:
    stub.add_response(
        "list_objects_v2",
        {"Contents": objects, "IsTruncated": False},
        {"Bucket": BUCKET, "Prefix": FOLDER},
    )


def complete_folder_objects() -> list[dict[str, Any]]:
    return [
        obj(PART2, 200, OLD, "etag2"),
        obj(PART1, 100, OLD, "etag1"),
        obj(BULLETIN, 10, OLD, "etagdoc"),
        obj(MARKER, 0, NOW - timedelta(minutes=30), "etagmarker"),
    ]


def test_discover_complete_folder() -> None:
    client = make_client()
    stub = Stubber(client)
    stub_folders(stub, ["SPX 12.20.26"])
    stub_objects(stub, complete_folder_objects())
    stub.activate()
    items = list(build(client).discover(None))
    assert len(items) == 1
    item = items[0]
    assert item.source_type == "s3"
    assert item.service_date == date(2026, 12, 20)
    assert item.title == "SPX 12.20.26"
    assert [p.name for p in item.parts] == ["part1.mp4", "part2.mp4"]
    assert item.parts[0].size == 100
    assert item.parts[0].checksum == "etag1"
    assert item.hints["documents"] == ["bulletin.pdf"]
    assert item.source_ref == f"s3://{BUCKET}/{FOLDER}"
    stub.assert_no_pending_responses()


def test_discover_skips_folder_without_marker() -> None:
    client = make_client()
    stub = Stubber(client)
    stub_folders(stub, ["SPX 12.20.26"])
    stub_objects(stub, [o for o in complete_folder_objects() if o["Key"] != MARKER])
    stub.activate()
    assert list(build(client).discover(None)) == []


def test_discover_skips_part_newer_than_marker() -> None:
    client = make_client()
    stub = Stubber(client)
    stub_folders(stub, ["SPX 12.20.26"])
    objects = complete_folder_objects()
    objects[1]["LastModified"] = NOW - timedelta(minutes=1)
    stub_objects(stub, objects)
    stub.activate()
    assert list(build(client).discover(None)) == []


def test_discover_stable_fallback_without_marker() -> None:
    client = make_client()
    stub = Stubber(client)
    stub_folders(stub, ["SPX 12.20.26"])
    objects = [o for o in complete_folder_objects() if o["Key"] != MARKER]
    stub_objects(stub, objects)
    stub.activate()
    found = build(client, require_marker=False, stable_minutes=10).discover(None)
    assert len(list(found)) == 1


def test_discover_stable_fallback_skips_recent_parts() -> None:
    client = make_client()
    stub = Stubber(client)
    stub_folders(stub, ["SPX 12.20.26"])
    objects = [o for o in complete_folder_objects() if o["Key"] != MARKER]
    objects[0]["LastModified"] = NOW - timedelta(minutes=2)
    stub_objects(stub, objects)
    stub.activate()
    found = build(client, require_marker=False, stable_minutes=10).discover(None)
    assert list(found) == []


def test_discover_ignores_nonmatching_and_undated_folders() -> None:
    client = make_client()
    stub = Stubber(client)
    stub_folders(stub, ["random", "SPX nodate"])
    stub.add_response(
        "list_objects_v2",
        {"Contents": complete_folder_objects(), "IsTruncated": False},
        {"Bucket": BUCKET, "Prefix": "incoming/SPX nodate/"},
    )
    stub.activate()
    assert list(build(client).discover(None)) == []


def test_discover_since_filters_older_services() -> None:
    client = make_client()
    stub = Stubber(client)
    stub_folders(stub, ["SPX 12.20.26"])
    stub.activate()
    assert list(build(client).discover(datetime(2026, 12, 21, tzinfo=UTC))) == []


def _item() -> SourceItem:
    return SourceItem(
        source_type="s3",
        source_ref=f"s3://{BUCKET}/{FOLDER}",
        parts=(SourcePart(ref=PART1, name="part1.mp4", size=100, checksum="etag1"),),
        title="SPX 12.20.26",
        service_date=date(2026, 12, 20),
    )


def test_fetch_media_returns_presigned_remote_media(tmp_path: Path) -> None:
    client = make_client()
    stub = Stubber(client)
    stub.add_response(
        "head_object",
        {"ContentLength": 100, "ETag": '"etag1"'},
        {"Bucket": BUCKET, "Key": PART1},
    )
    stub.activate()
    media = build(client).fetch_media(_item(), tmp_path)
    assert len(media) == 1
    part = media[0]
    assert not isinstance(part, Path)
    assert part.name == "01-part1.mp4"
    assert part.url.startswith(f"https://{BUCKET}.s3.")
    assert "X-Amz-Expires=172800" in part.url
    assert "X-Amz-Signature=" in part.url
    assert part.key == "\0".join(["s3", BUCKET, PART1, "100", "etag1"])
    assert part.size == 100
    assert part.headers() == {}


def test_fetch_media_raises_when_part_changed(tmp_path: Path) -> None:
    client = make_client()
    stub = Stubber(client)
    stub.add_response(
        "head_object",
        {"ContentLength": 100, "ETag": '"different"'},
        {"Bucket": BUCKET, "Key": PART1},
    )
    stub.activate()
    with pytest.raises(SourceNotReadyError, match="changed since discovery"):
        build(client).fetch_media(_item(), tmp_path)


def test_fetch_media_raises_when_part_gone(tmp_path: Path) -> None:
    client = make_client()
    stub = Stubber(client)
    stub.add_client_error("head_object", service_error_code="404")
    stub.activate()
    with pytest.raises(SourceNotReadyError, match="no longer exists"):
        build(client).fetch_media(_item(), tmp_path)


def test_check_ok() -> None:
    client = make_client()
    stub = Stubber(client)
    stub.add_response("head_bucket", {}, {"Bucket": BUCKET})
    stub.add_response(
        "list_objects_v2",
        {"IsTruncated": False},
        {"Bucket": BUCKET, "Prefix": "incoming/", "MaxKeys": 1},
    )
    stub.activate()
    result = build(client).check()
    assert result.ok
    assert BUCKET in result.message


def test_check_failure() -> None:
    client = make_client()
    stub = Stubber(client)
    stub.add_client_error("head_bucket", service_error_code="403")
    stub.activate()
    result = build(client).check()
    assert not result.ok


def test_fetch_downloads_parts(tmp_path: Path) -> None:
    client = make_client()
    stub = Stubber(client)
    stub.add_response(
        "head_object",
        {"ContentLength": 100, "ETag": '"etag1"'},
        {"Bucket": BUCKET, "Key": PART1},
    )
    stub.activate()

    def fake_download(bucket: str, key: str, filename: str) -> None:
        assert bucket == BUCKET and key == PART1
        Path(filename).write_bytes(b"x" * 100)

    client.download_file = fake_download  # type: ignore[method-assign]
    paths = build(client).fetch(_item(), tmp_path)
    assert [p.name for p in paths] == ["01-part1.mp4"]
    assert paths[0].stat().st_size == 100


def test_fetch_document(tmp_path: Path) -> None:
    client = make_client()
    stub = Stubber(client)
    stub.add_response(
        "head_object",
        {"ContentLength": 10, "ETag": '"etagdoc"'},
        {"Bucket": BUCKET, "Key": BULLETIN},
    )
    stub.add_response(
        "head_object",
        {"ContentLength": 10, "ETag": '"etagdoc"'},
        {"Bucket": BUCKET, "Key": BULLETIN},
    )
    stub.activate()

    def fake_download(bucket: str, key: str, filename: str) -> None:
        Path(filename).write_bytes(b"x" * 10)

    client.download_file = fake_download  # type: ignore[method-assign]
    found = build(client).fetch_document(_item(), "bulletin.pdf", tmp_path)
    assert found is not None
    assert found.name == "etagdoc-bulletin.pdf"
    # Unchanged document is reused without a second download.
    again = build(client).fetch_document(_item(), "bulletin.pdf", tmp_path)
    assert again == found


def test_fetch_document_missing(tmp_path: Path) -> None:
    client = make_client()
    stub = Stubber(client)
    stub.add_client_error("head_object", service_error_code="404")
    stub.activate()
    assert build(client).fetch_document(_item(), "missing.pdf", tmp_path) is None


def test_options_validation() -> None:
    from georg.core.errors import ConfigError

    with pytest.raises(ConfigError):
        build(make_client(), prefix="no-trailing-slash")
    with pytest.raises(ConfigError):
        build(make_client(), unknown_option=True)
