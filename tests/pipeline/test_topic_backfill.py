# SPDX-License-Identifier: AGPL-3.0-only
"""Offline tests for curated topic classification and archive backfill."""

import json
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine

import georg.pipeline.topics as topics_module
from georg.core.config import GeorgConfig, OutputConfig
from georg.db.engine import session_factory
from georg.llm.chat import ChatMessage, ChatResult
from georg.modules.outputs.static_archive import output as output_module
from georg.modules.outputs.static_archive.output import StaticArchiveOutput
from georg.pipeline.service import backfill_archive_topics
from georg.pipeline.topics import (
    DEFAULT_TOPIC_TAXONOMY,
    TopicClassifier,
    backfill_static_archive_topics,
    filter_taxonomy_topics,
    load_taxonomy,
    parse_classification_json,
    validate_chat_base_url,
)


class FakeS3:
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
        keys = sorted(key for key in self.objects if key.startswith(prefix))
        return keys[:max_keys] if max_keys is not None else keys

    def delete(self, key: str) -> None:
        self.objects.pop(key, None)


class FakeChatClient:
    """Prompt-inspecting fake ChatClient; it never uses the network."""

    def __init__(self, responses: dict[str, list[str | Exception]] | None = None) -> None:
        self.responses = responses or {}
        self.calls: list[str] = []
        self.model_calls: list[str] = []

    def complete(
        self,
        messages: Sequence[ChatMessage],
        *,
        model: str,
        temperature: float | None = None,
    ) -> ChatResult:
        prompt = messages[-1]["content"]
        self.calls.append(prompt)
        self.model_calls.append(model)
        title = next(
            (
                line.removeprefix("Title: ")
                for line in prompt.splitlines()
                if line.startswith("Title: ")
            ),
            "",
        )
        values = self.responses.get(title, ['{"topics":["Faith"]}'])
        index = sum(1 for call in self.calls if f"Title: {title}\n" in call) - 1
        value = values[min(index, len(values) - 1)]
        if isinstance(value, Exception):
            raise value
        return ChatResult(content=value, finish_reason="stop", model=model)


def _output(store: FakeS3) -> StaticArchiveOutput:
    return StaticArchiveOutput(
        OutputConfig(
            name="archive",
            type="static_archive",
            renditions=("sermon",),
            transcript=True,
            options={
                "bucket": "sermons-bucket",
                "region": "us-east-2",
                "base_url": "https://sermons.example.org",
                "church_name": "Example Church",
                "archive_title": "Sermon Archive",
                "accent": "#354f8c",
            },
        ),
        store=store,
    )


def _state(
    title: str,
    *,
    topics: Sequence[str] = (),
    transcript: str | None = "A sermon transcript.",
    summary: str | None = None,
) -> dict[str, Any]:
    return {
        "schema": 2,
        "state": "published",
        "service_date": "2010-01-03",
        "metadata": {"title": title, "topics": list(topics), "scripture": ["John 3:16"]},
        "summary": summary,
        "transcript_markdown": transcript,
        "updated_at": "2010-01-03T00:00:00+00:00",
        "content_hash": "old",
    }


def _put_state(
    store: FakeS3, name: str, state: dict[str, Any], *, prefix: str = "_meta/sermons"
) -> str:
    key = f"{prefix}/{name}.json"
    store.objects[key] = json.dumps(state).encode()
    return key


def _put_build_manifest(store: FakeS3, built_at: str) -> None:
    store.objects["_meta/build.json"] = json.dumps(
        {
            "schema": 1,
            "generator": "georg.static_archive",
            "built_at": built_at,
            "objects": {},
            "complete": True,
        }
    ).encode()


def _read_state(store: FakeS3, key: str) -> dict[str, Any]:
    raw = store.objects[key]
    value = json.loads(raw)
    assert isinstance(value, dict)
    return value


def _classifier(
    chat: FakeChatClient, taxonomy: Sequence[str] = DEFAULT_TOPIC_TAXONOMY
) -> TopicClassifier:
    return TopicClassifier(chat, model="test-model", taxonomy=taxonomy)


def test_default_taxonomy_is_curated_and_bounded() -> None:
    assert 35 <= len(DEFAULT_TOPIC_TAXONOMY) <= 45
    assert len({_topic.casefold() for _topic in DEFAULT_TOPIC_TAXONOMY}) == len(
        DEFAULT_TOPIC_TAXONOMY
    )
    assert "Grace & Justification" in DEFAULT_TOPIC_TAXONOMY
    assert "Kingdom of God" in DEFAULT_TOPIC_TAXONOMY


def test_chat_base_url_requires_https_except_loopback() -> None:
    validate_chat_base_url("https://api.openai.com/v1")
    validate_chat_base_url("http://localhost:11434/v1")
    validate_chat_base_url("http://127.0.0.1:11434/v1")
    with pytest.raises(Exception, match="https"):
        validate_chat_base_url("http://llm.example.org/v1")
    with pytest.raises(Exception, match="https"):
        validate_chat_base_url("http://192.0.2.10/v1")


def test_taxonomy_filter_canonicalizes_rejects_and_caps() -> None:
    assert filter_taxonomy_topics(
        ["faith", "FAITH", "Invented", "Prayer", "Hope & Comfort", "Love & Neighbor", "Easter"],
        DEFAULT_TOPIC_TAXONOMY,
    ) == ("Faith", "Prayer", "Hope & Comfort", "Love & Neighbor")
    assert filter_taxonomy_topics("Faith", DEFAULT_TOPIC_TAXONOMY) == ()


def test_strict_classification_json_rejects_extra_keys_and_unknown_only() -> None:
    with pytest.raises(Exception, match="exactly"):
        parse_classification_json('{"topics":["Faith"],"other":true}', DEFAULT_TOPIC_TAXONOMY)
    with pytest.raises(Exception, match="no topic"):
        parse_classification_json('{"topics":["Invented"]}', DEFAULT_TOPIC_TAXONOMY)
    assert parse_classification_json('{"topics":["faith"]}', DEFAULT_TOPIC_TAXONOMY) == ("Faith",)


def test_taxonomy_file_supports_newlines_and_json_list(tmp_path: Path) -> None:
    newline = tmp_path / "topics.txt"
    newline.write_text("Faith\nPrayer\n", encoding="utf-8")
    assert load_taxonomy(newline) == ("Faith", "Prayer")
    json_file = tmp_path / "topics.json"
    json_file.write_text('["Faith", " prayer "]', encoding="utf-8")
    assert load_taxonomy(json_file) == ("Faith", "prayer")
    duplicate = tmp_path / "duplicate.txt"
    duplicate.write_text("Faith\nfaith\n", encoding="utf-8")
    with pytest.raises(Exception, match="duplicate"):
        load_taxonomy(duplicate)


def test_classifier_retries_malformed_json_and_bounds_transcript() -> None:
    chat = FakeChatClient({"Long": ["not json", '{"topics":["faith", "Prayer"]}']})
    classifier = _classifier(chat)
    state = _state("Long", transcript="x" * 7_000)
    assert classifier.classify(state) == ("Faith", "Prayer")
    assert len(chat.calls) == 2
    excerpt = chat.calls[0].split("Transcript excerpt:\n", 1)[1]
    assert len(excerpt) == 6_000
    assert chat.model_calls == ["test-model", "test-model"]


def test_backfill_skips_tagged_and_empty_and_rebuilds_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeS3()
    output = _output(store)
    untagged = _put_state(store, "untagged", _state("Untagged"))
    _put_state(store, "tagged", _state("Tagged", topics=["Faith"]))
    _put_state(store, "empty", _state("Empty", transcript=None, summary=None))
    rebuilds: list[int] = []
    monkeypatch.setattr(
        output,
        "rebuild",
        lambda: rebuilds.append(
            sum(bool(_read_state(store, key)["metadata"]["topics"]) for key in (untagged,))
        ),
    )
    result = backfill_static_archive_topics(output, _classifier(FakeChatClient()), concurrency=2)
    assert result.scanned == 3
    assert result.skipped_already_tagged == 1
    assert result.skipped_empty == 1
    assert result.tagged == 1
    assert result.failed == 0
    assert result.rebuilt is True
    assert rebuilds == [1]
    assert _read_state(store, untagged)["metadata"]["topics"] == ["Faith"]
    assert _read_state(store, untagged)["content_hash"] != "old"


def test_backfill_force_reclassifies_already_tagged(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeS3()
    output = _output(store)
    key = _put_state(store, "tagged", _state("Tagged", topics=["Faith"]))
    monkeypatch.setattr(output, "rebuild", lambda: None)
    result = backfill_static_archive_topics(
        output,
        _classifier(FakeChatClient({"Tagged": ['{"topics":["Prayer"]}']})),
        force=True,
    )
    assert result.skipped_already_tagged == 0
    assert result.tagged == 1
    assert _read_state(store, key)["metadata"]["topics"] == ["Prayer"]


def test_backfill_dry_run_writes_nothing_and_never_rebuilds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeS3()
    output = _output(store)
    key = _put_state(store, "untagged", _state("Untagged"))
    before = store.objects[key]
    monkeypatch.setattr(output, "rebuild", lambda: pytest.fail("rebuild called"))
    result = backfill_static_archive_topics(output, _classifier(FakeChatClient()), dry_run=True)
    assert result.tagged == 1
    assert result.rebuilt is False
    assert store.objects[key] == before


def test_backfill_limit_bounds_classifications(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeS3()
    output = _output(store)
    first = _put_state(store, "a", _state("First"))
    second = _put_state(store, "b", _state("Second"))
    monkeypatch.setattr(output, "rebuild", lambda: None)
    chat = FakeChatClient()
    result = backfill_static_archive_topics(output, _classifier(chat), limit=1)
    assert result.tagged == 1
    assert len(chat.calls) == 1
    tagged_keys = [key for key in (first, second) if _read_state(store, key)["metadata"]["topics"]]
    assert len(tagged_keys) == 1


def test_partial_failure_is_resumable(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeS3()
    output = _output(store)
    good_key = _put_state(store, "good", _state("Good"))
    bad_key = _put_state(store, "bad", _state("Bad"))
    rebuilds: list[str] = []
    monkeypatch.setattr(output, "rebuild", lambda: rebuilds.append("rebuild"))
    chat = FakeChatClient(
        {
            "Good": ['{"topics":["Faith"]}'],
            "Bad": ["not json", "not json", '{"topics":["Prayer"]}'],
        }
    )
    first = backfill_static_archive_topics(output, _classifier(chat))
    assert first.tagged == 1
    assert first.failed == 1
    assert len(rebuilds) == 1
    assert _read_state(store, good_key)["metadata"]["topics"] == ["Faith"]
    assert _read_state(store, bad_key)["metadata"]["topics"] == []

    second = backfill_static_archive_topics(output, _classifier(chat))
    assert second.scanned == 2
    assert second.skipped_already_tagged == 1
    assert second.tagged == 1
    assert second.failed == 0
    assert _read_state(store, bad_key)["metadata"]["topics"] == ["Prayer"]
    assert len(rebuilds) == 2


def test_backfill_never_overwrites_state_changed_during_classification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeS3()
    output = _output(store)
    key = _put_state(store, "sermon", _state("Original"))
    monkeypatch.setattr(output, "rebuild", lambda: None)

    class MutatingChat(FakeChatClient):
        def complete(
            self,
            messages: Sequence[ChatMessage],
            *,
            model: str,
            temperature: float | None = None,
        ) -> ChatResult:
            replacement = _state("Corrected", transcript="Corrected transcript.")
            store.objects[key] = json.dumps(replacement).encode()
            return super().complete(messages, model=model, temperature=temperature)

    result = backfill_static_archive_topics(output, _classifier(MutatingChat()))
    assert result.tagged == 0
    assert result.failed == 1
    assert "state changed during classification" in result.failures[0]
    assert _read_state(store, key)["metadata"]["title"] == "Corrected"
    assert _read_state(store, key)["metadata"]["topics"] == []


def test_interrupt_cancels_queued_classification_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeS3()
    output = _output(store)
    for name in ("a", "b", "c"):
        _put_state(store, name, _state(f"Sermon {name}"))
    started = threading.Event()
    release = threading.Event()
    calls = 0

    class BlockingClassifier:
        def classify(self, state: dict[str, Any]) -> tuple[str, ...]:
            nonlocal calls
            calls += 1
            started.set()
            release.wait(2)
            return ("Faith",)

    def interrupted_as_completed(futures: object) -> Any:
        started.wait(2)
        raise KeyboardInterrupt

    monkeypatch.setattr(topics_module, "as_completed", interrupted_as_completed)
    with pytest.raises(KeyboardInterrupt):
        backfill_static_archive_topics(output, BlockingClassifier(), concurrency=2)
    release.set()
    time.sleep(0.05)
    assert 1 <= calls < 3


def test_no_rebuild_and_corrupt_state_resilience(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeS3()
    output = _output(store)
    key = _put_state(store, "good", _state("Good"))
    store.objects["_meta/sermons/corrupt.json"] = b"not json"
    monkeypatch.setattr(output, "rebuild", lambda: pytest.fail("rebuild called"))
    result = backfill_static_archive_topics(output, _classifier(FakeChatClient()), no_rebuild=True)
    assert result.scanned == 2
    assert result.tagged == 1
    assert result.failed == 1
    assert result.rebuilt is False
    assert _read_state(store, key)["metadata"]["topics"] == ["Faith"]


def test_interrupted_rebuild_resumes_when_state_is_newer_than_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeS3()
    output = _output(store)
    state = _state("Tagged", topics=["Faith"])
    state["updated_at"] = "2010-01-04T00:00:00+00:00"
    _put_state(store, "tagged", state)
    _put_build_manifest(store, "2010-01-03T12:00:00+00:00")
    rebuilds: list[str] = []
    monkeypatch.setattr(output, "rebuild", lambda: rebuilds.append("rebuild"))

    result = backfill_static_archive_topics(output, _classifier(FakeChatClient()))

    assert result.scanned == 1
    assert result.skipped_already_tagged == 1
    assert result.tagged == 0
    assert result.rebuilt is True
    assert rebuilds == ["rebuild"]


def test_up_to_date_already_tagged_archive_does_not_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeS3()
    output = _output(store)
    _put_state(store, "tagged", _state("Tagged", topics=["Faith"]))
    _put_build_manifest(store, "2010-01-03T12:00:00+00:00")
    monkeypatch.setattr(output, "rebuild", lambda: pytest.fail("rebuild called"))

    result = backfill_static_archive_topics(output, _classifier(FakeChatClient()))

    assert result.scanned == 1
    assert result.skipped_already_tagged == 1
    assert result.tagged == 0
    assert result.rebuilt is False


def test_publications_state_prefix_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeS3()
    output = _output(store)
    key = _put_state(store, "legacy", _state("Legacy"), prefix="_meta/publications")
    monkeypatch.setattr(output, "rebuild", lambda: None)
    result = backfill_static_archive_topics(output, _classifier(FakeChatClient()))
    assert result.scanned == 1
    assert result.tagged == 1
    assert _read_state(store, key)["metadata"]["topics"] == ["Faith"]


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


def test_service_builds_archive_and_chat_classifier(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FakeS3()
    monkeypatch.setattr(output_module, "default_store", lambda **kwargs: store)
    rebuilds: list[str] = []
    monkeypatch.setattr(StaticArchiveOutput, "rebuild", lambda self: rebuilds.append(self.name))
    key = _put_state(store, "service", _state("Service"))
    result = backfill_archive_topics(
        _config(tmp_path),
        session_factory(engine),
        "archive",
        chat_client=FakeChatClient({"Service": ['{"topics":["Hope & Comfort"]}']}),
        model="offline-model",
        taxonomy=("Hope & Comfort",),
    )
    assert result.output_name == "archive"
    assert result.tagged == 1
    assert rebuilds == ["archive"]
    assert _read_state(store, key)["metadata"]["topics"] == ["Hope & Comfort"]
