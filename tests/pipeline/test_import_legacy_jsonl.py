# SPDX-License-Identifier: AGPL-3.0-only
"""Offline tests for the bulk JSONL legacy-import service helper."""

import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine

from georg.core.config import GeorgConfig
from georg.db.engine import session_factory
from georg.modules.outputs.static_archive import output as output_module
from georg.pipeline.service import import_legacy_jsonl, import_legacy_sermons


class FakeS3:
    """Minimal in-memory object store for the static archive."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put(self, key: str, data: bytes, *, content_type: str, cache_control: str) -> None:
        self.objects[key] = data

    def get(self, key: str) -> bytes | None:
        return self.objects.get(key)

    def head(self, key: str) -> Any:
        if key not in self.objects:
            return None
        from georg.modules.outputs.static_archive.storage import StoredObject

        return StoredObject(key=key, size=len(self.objects[key]))

    def list_keys(self, prefix: str, max_keys: int | None = None) -> list[str]:
        keys = sorted(k for k in self.objects if k.startswith(prefix))
        return keys[:max_keys] if max_keys is not None else keys

    def delete(self, key: str) -> None:
        self.objects.pop(key, None)


def _config(tmp_path: Path) -> GeorgConfig:
    return GeorgConfig.model_validate(
        {
            "instance": "test",
            "data_dir": tmp_path / "data",
            "inputs": [],
            "processors": {
                key: {"type": "unused"}
                for key in ("classifier", "detector", "transcriber", "formatter", "metadata")
            },
            "outputs": [
                {
                    "name": "archive",
                    "type": "static_archive",
                    "renditions": ["sermon"],
                    "transcript": True,
                    "options": {
                        "bucket": "sermons-bucket",
                        "region": "us-east-2",
                        "base_url": "https://sermons.example.org",
                        "church_name": "Example Church",
                        "archive_title": "Sermon Archive",
                        "accent": "#354f8c",
                    },
                }
            ],
        }
    )


@pytest.fixture
def archive_store(monkeypatch: pytest.MonkeyPatch) -> FakeS3:
    store = FakeS3()
    monkeypatch.setattr(output_module, "default_store", lambda **kwargs: store)
    return store


def fake_head(url: str, timeout: float) -> tuple[int, dict[str, str]]:
    return 200, {"Content-Length": "45678", "Content-Type": "audio/mpeg"}


def test_import_legacy_jsonl_dry_run_verifies_but_writes_nothing(
    engine: Engine, tmp_path: Path, archive_store: FakeS3
) -> None:
    result = import_legacy_jsonl(
        _config(tmp_path),
        session_factory(engine),
        "archive",
        '{"date":"2010-01-03","title":"Old","url":"https://files.example.org/a.mp3",'
        '"source_paths":["/sermons/old/"]}\n',
        dry_run=True,
        head_fn=fake_head,
    )
    assert result.imported == 1
    assert result.refs == ()
    assert result.source_paths == {"old-63e78e13b2": ("/sermons/old/",)}
    assert archive_store.objects == {}


def test_import_legacy_jsonl_imports_audio_and_text_only_rows(
    engine: Engine, tmp_path: Path, archive_store: FakeS3
) -> None:
    text = "\n".join(
        [
            json.dumps(
                {
                    "legacy_id": "audio-1",
                    "date": "2010-01-03",
                    "title": "Audio sermon",
                    "url": "https://files.example.org/a.mp3",
                    "preacher": "Rev. A",
                    "topics": ["Hope"],
                    "published_at": "2010-01-03T16:00:00Z",
                    "feed_guid": "https://legacy.example.org/audio-sermon/",
                    "source_paths": ["/sermons/audio-sermon/"],
                }
            ),
            json.dumps(
                {
                    "legacy_id": "text-1",
                    "date": "2009-02-06",
                    "title": "Text sermon",
                    "transcript_markdown": "First paragraph.\n\nSecond paragraph.",
                    "source_paths": ["/sermons/text-sermon/"],
                }
            ),
        ]
    )
    result = import_legacy_jsonl(
        _config(tmp_path),
        session_factory(engine),
        "archive",
        text + "\n",
        head_fn=fake_head,
    )
    assert result.imported == 2
    assert len(result.refs) == 2
    assert result.target_urls["audio-1"].startswith("https://sermons.example.org/sermons/2010/")
    states = [
        json.loads(raw)
        for key, raw in archive_store.objects.items()
        if key.startswith("_meta/publications/")
    ]
    by_legacy = {state["legacy_id"]: state for state in states}
    assert by_legacy["audio-1"]["audio"]["size"] == 45678
    assert by_legacy["audio-1"]["audio"]["mime"] == "audio/mpeg"
    assert by_legacy["audio-1"]["metadata"]["topics"] == ["Hope"]
    assert by_legacy["audio-1"]["first_published_at"] == "2010-01-03T16:00:00+00:00"
    assert by_legacy["text-1"]["audio"] is None
    assert by_legacy["text-1"]["transcript_markdown"] == "First paragraph.\n\nSecond paragraph."
    feed = archive_store.objects["feed.xml"].decode()
    assert "Text sermon" not in feed
    assert "<itunes:author>Rev. A</itunes:author>" in feed


def test_import_legacy_jsonl_normalizes_mime_parameters(
    engine: Engine, tmp_path: Path, archive_store: FakeS3
) -> None:
    import_legacy_jsonl(
        _config(tmp_path),
        session_factory(engine),
        "archive",
        '{"date":"2010-01-03","title":"Audio","url":"https://files.example.org/a.mp3",'
        '"size":45678,"mime":"audio/mpeg; charset=binary"}\n',
    )
    states = [
        json.loads(raw)
        for key, raw in archive_store.objects.items()
        if key.startswith("_meta/publications/")
    ]
    assert states[0]["audio"]["mime"] == "audio/mpeg"


def test_import_legacy_jsonl_rejects_malformed_row_before_writes(
    engine: Engine, tmp_path: Path, archive_store: FakeS3
) -> None:
    sessions = session_factory(engine)
    with pytest.raises(Exception, match="malformed legacy JSONL"):
        import_legacy_jsonl(
            _config(tmp_path),
            sessions,
            "archive",
            '{"date":"bad","title":"Broken"}\n',
            head_fn=fake_head,
        )
    assert archive_store.objects == {}


def test_legacy_admin_reimport_preserves_topics_when_field_is_omitted(
    engine: Engine, tmp_path: Path, archive_store: FakeS3
) -> None:
    base_item = {
        "legacy_id": "audio-1",
        "service_date": "2010-01-03",
        "title": "Audio sermon",
        "url": "https://files.example.org/a.mp3",
        "size": 45678,
        "mime": "audio/mpeg",
    }
    sessions = session_factory(engine)
    import_legacy_sermons(
        _config(tmp_path), sessions, "archive", [{**base_item, "topics": ["Hope"]}]
    )
    import_legacy_sermons(
        _config(tmp_path), sessions, "archive", [{**base_item, "title": "Corrected title"}]
    )
    states = [
        json.loads(raw)
        for key, raw in archive_store.objects.items()
        if key.startswith("_meta/publications/")
    ]
    assert len(states) == 1
    assert states[0]["metadata"]["title"] == "Corrected title"
    assert states[0]["metadata"]["topics"] == ["Hope"]
