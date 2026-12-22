# SPDX-License-Identifier: AGPL-3.0-only
"""Curated-topic classification and resumable static-archive backfill."""

import copy
import hashlib
import ipaddress
import json
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlsplit

from georg.core.errors import ConfigError
from georg.llm.chat import ChatMessage, ChatResult

if TYPE_CHECKING:
    from georg.modules.outputs.static_archive.output import StaticArchiveOutput

DEFAULT_TOPIC_TAXONOMY: tuple[str, ...] = (
    "Grace & Justification",
    "Faith",
    "Repentance & Forgiveness",
    "Baptism",
    "Lord's Supper",
    "Law & Gospel",
    "Prayer",
    "Suffering & the Cross",
    "Resurrection & Eternal Life",
    "Creation & Providence",
    "Incarnation",
    "Holy Spirit",
    "Church & Fellowship",
    "Vocation & Service",
    "Marriage & Family",
    "Love & Neighbor",
    "Worship & Liturgy",
    "Scripture & Word of God",
    "Temptation & Spiritual Warfare",
    "Hope & Comfort",
    "Advent & Second Coming",
    "Christmas",
    "Epiphany",
    "Lent",
    "Holy Week & Good Friday",
    "Easter",
    "Pentecost",
    "Trinity",
    "Mission & Evangelism",
    "Stewardship & Generosity",
    "Mercy & Justice",
    "Saints & Martyrs",
    "Angels",
    "Death & Grief",
    "Joy & Thanksgiving",
    "Humility",
    "Obedience & Discipleship",
    "Peace & Anxiety",
    "Covenant & Promise",
    "Kingdom of God",
)
"""Broadly useful curated topics; LLM output is never allowed outside this set."""

MAX_TOPICS = 4
TRANSCRIPT_EXCERPT_CHARS = 6_000
STATE_PREFIXES = ("_meta/sermons/", "_meta/publications/")
"""Preferred current convention first, with the pre-migration convention as fallback."""


class TopicClassificationError(Exception):
    """One sermon could not be classified into usable curated topics."""


def validate_chat_base_url(base_url: str) -> None:
    """Reject plaintext endpoints except loopback-only development servers."""
    parts = urlsplit(base_url)
    if parts.scheme == "https" and parts.netloc:
        return
    host = parts.hostname
    is_loopback = host == "localhost"
    if not is_loopback and host:
        try:
            is_loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            is_loopback = False
    if parts.scheme != "http" or not parts.netloc or not is_loopback:
        raise ConfigError("topic backfill base_url must use https, or http only for loopback")


class TopicChatClient(Protocol):
    """The narrow `ChatClient` surface used by the classifier."""

    def complete(
        self,
        messages: Sequence[ChatMessage],
        *,
        model: str,
        temperature: float | None = None,
    ) -> ChatResult:
        """Complete one chat request."""
        ...


def _topic_key(value: str) -> str:
    return " ".join(value.casefold().split())


def validate_taxonomy(topics: Sequence[str]) -> tuple[str, ...]:
    """Return a cleaned taxonomy, rejecting empty and duplicate labels."""
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in topics:
        topic = " ".join(str(raw).split())
        if not topic:
            raise ConfigError("topic taxonomy contains an empty label")
        key = _topic_key(topic)
        if key in seen:
            raise ConfigError(f"topic taxonomy contains duplicate label {topic!r}")
        seen.add(key)
        cleaned.append(topic)
    if not cleaned:
        raise ConfigError("topic taxonomy must contain at least one topic")
    return tuple(cleaned)


def load_taxonomy(path: Path) -> tuple[str, ...]:
    """Load a newline-separated or JSON-list taxonomy override."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read taxonomy file {path}: {exc}") from exc
    stripped = text.strip()
    if stripped.startswith("["):
        try:
            raw = json.loads(stripped)
        except ValueError as exc:
            raise ConfigError(f"{path}: taxonomy JSON is malformed: {exc}") from exc
        if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
            raise ConfigError(f"{path}: taxonomy JSON must be a list of strings")
        return validate_taxonomy(raw)
    return validate_taxonomy([line.strip() for line in text.splitlines() if line.strip()])


def filter_taxonomy_topics(raw_topics: object, taxonomy: Sequence[str]) -> tuple[str, ...]:
    """Canonical taxonomy labels present in `raw_topics`, deduplicated and capped at four."""
    if not isinstance(raw_topics, list | tuple):
        return ()
    canonical = {_topic_key(topic): topic for topic in taxonomy}
    selected: list[str] = []
    seen: set[str] = set()
    for raw in raw_topics:
        if not isinstance(raw, str):
            continue
        key = _topic_key(raw)
        topic = canonical.get(key)
        if topic is None or key in seen:
            continue
        seen.add(key)
        selected.append(topic)
        if len(selected) == MAX_TOPICS:
            break
    return tuple(selected)


def parse_classification_json(content: str, taxonomy: Sequence[str]) -> tuple[str, ...]:
    """Parse the strict `{"topics": [...]}` classifier response."""
    try:
        payload = json.loads(content)
    except ValueError as exc:
        raise TopicClassificationError("classifier response is not valid JSON") from exc
    if not isinstance(payload, dict) or set(payload) != {"topics"}:
        raise TopicClassificationError('classifier response must be exactly {"topics": [...]}')
    topics = filter_taxonomy_topics(payload.get("topics"), taxonomy)
    if not topics:
        raise TopicClassificationError("classifier selected no topic from the active taxonomy")
    return topics


def _metadata(state: dict[str, Any]) -> dict[str, Any]:
    metadata = state.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def _string_values(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,) if value.strip() else ()
    if isinstance(value, list | tuple):
        return tuple(str(item) for item in value if str(item).strip())
    return ()


def sermon_text_fields(state: dict[str, Any]) -> dict[str, str]:
    """The bounded sermon text sent to the topic classifier."""
    metadata = _metadata(state)
    transcript = str(state.get("transcript_markdown") or "")
    return {
        "title": str(metadata.get("title") or ""),
        "occasion": str(metadata.get("occasion") or ""),
        "scripture": "; ".join(_string_values(metadata.get("scripture"))),
        "summary": str(state.get("summary") or ""),
        "transcript_excerpt": transcript[:TRANSCRIPT_EXCERPT_CHARS],
    }


def has_classifiable_text(state: dict[str, Any]) -> bool:
    """Whether the state has transcript or summary text worth classifying."""
    transcript = str(state.get("transcript_markdown") or "").strip()
    summary = str(state.get("summary") or "").strip()
    return bool(transcript or summary)


def existing_topics(state: dict[str, Any]) -> tuple[str, ...]:
    """Existing non-empty topic labels in a state object."""
    return _string_values(_metadata(state).get("topics"))


class TopicClassifier:
    """OpenAI-compatible curated-topic classifier."""

    def __init__(
        self,
        client: TopicChatClient,
        *,
        model: str,
        taxonomy: Sequence[str] = DEFAULT_TOPIC_TAXONOMY,
        attempts: int = 2,
    ) -> None:
        if attempts < 1:
            raise ValueError("attempts must be at least 1")
        self._client = client
        self._model = model
        self._taxonomy = validate_taxonomy(taxonomy)
        self._attempts = attempts

    def classify(self, state: dict[str, Any]) -> tuple[str, ...]:
        """Classify one sermon state into one to four curated topics."""
        fields = sermon_text_fields(state)
        taxonomy = "\n".join(f"- {topic}" for topic in self._taxonomy)
        system = (
            "You classify Christian sermons into a closed curated topic taxonomy. "
            "Choose only the most important 1 to 4 topics. Use taxonomy labels exactly, "
            "including capitalization and punctuation. Never invent another label. "
            'Return only a strict JSON object of the form {"topics": ["..."]}.'
        )
        user = (
            "Taxonomy:\n"
            f"{taxonomy}\n\n"
            f"Title: {fields['title']}\n"
            f"Occasion: {fields['occasion']}\n"
            f"Scripture: {fields['scripture']}\n"
            f"Summary: {fields['summary']}\n"
            f"Transcript excerpt:\n{fields['transcript_excerpt']}"
        )
        messages: list[ChatMessage] = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        last_error: Exception | None = None
        for _ in range(self._attempts):
            try:
                result = self._client.complete(messages, model=self._model, temperature=0.0)
                return parse_classification_json(result.content, self._taxonomy)
            except Exception as exc:
                last_error = exc
        raise TopicClassificationError(f"classification failed: {last_error}") from last_error


@dataclass(frozen=True)
class TopicBackfillResult:
    """Counts and per-sermon failures of one backfill run."""

    output_name: str
    scanned: int
    skipped_already_tagged: int
    skipped_empty: int
    tagged: int
    failed: int
    rebuilt: bool
    failures: tuple[str, ...] = ()


def _json_bytes(payload: object) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _state_keys(output: "StaticArchiveOutput") -> list[str]:
    for relative_prefix in STATE_PREFIXES:
        prefix = output._key(relative_prefix)
        keys = sorted(
            key
            for key in output._store.list_keys(prefix)
            if key.endswith(".json") and not key.endswith("/")
        )
        if keys:
            return keys
    return []


def _read_state(output: "StaticArchiveOutput", key: str) -> dict[str, Any]:
    raw = output._store.get(key)
    if raw is None:
        raise TopicClassificationError("state object disappeared while scanning")
    try:
        state = json.loads(raw)
    except ValueError as exc:
        raise TopicClassificationError(f"state object is malformed JSON: {exc}") from exc
    if not isinstance(state, dict):
        raise TopicClassificationError("state object is not a JSON object")
    return state


def _state_label(key: str, state: dict[str, Any]) -> str:
    title = _metadata(state).get("title")
    return str(title) if isinstance(title, str) and title.strip() else key.rsplit("/", 1)[-1]


def _updated_state(state: dict[str, Any], topics: Sequence[str], now: datetime) -> dict[str, Any]:
    updated = copy.deepcopy(state)
    metadata = updated.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        updated["metadata"] = metadata
    else:
        updated["metadata"] = dict(metadata)
        metadata = updated["metadata"]
    metadata["topics"] = list(topics)
    updated["updated_at"] = now.astimezone(UTC).isoformat()
    if "content_hash" in updated:
        content = {
            key: value
            for key, value in updated.items()
            if key not in ("content_hash", "updated_at")
        }
        updated["content_hash"] = hashlib.sha256(_json_bytes(content)).hexdigest()
    return updated


def _parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _rebuild_pending(
    output: "StaticArchiveOutput", records: Sequence[tuple[str, dict[str, Any]]]
) -> bool:
    """Whether any sermon state is newer than the last completed archive build."""
    built_at = _parse_timestamp(output._read_build_manifest().get("built_at"))
    if built_at is None:
        return False
    updated = [
        timestamp
        for _, state in records
        if (timestamp := _parse_timestamp(state.get("updated_at"))) is not None
    ]
    return bool(updated) and max(updated) >= built_at


def backfill_static_archive_topics(
    output: "StaticArchiveOutput",
    classifier: TopicClassifier,
    *,
    limit: int | None = None,
    force: bool = False,
    dry_run: bool = False,
    no_rebuild: bool = False,
    concurrency: int = 1,
    progress: Callable[[str], None] | None = None,
) -> TopicBackfillResult:
    """Tag eligible static-archive sermon states and rebuild the public archive once.

    Every successful state write happens before work continues, so interrupting a long
    run leaves completed sermons tagged and a later run resumes after them.
    """
    if limit is not None and limit < 1:
        raise ValueError("limit must be positive")
    if concurrency < 1:
        raise ValueError("concurrency must be at least 1")

    keys = _state_keys(output)
    records: list[tuple[str, dict[str, Any]]] = []
    failures: list[str] = []
    for key in keys:
        try:
            records.append((key, _read_state(output, key)))
        except TopicClassificationError as exc:
            failures.append(f"{key}: {exc}")
    pending_rebuild = _rebuild_pending(output, records)

    skipped_already_tagged = 0
    skipped_empty = 0
    candidates: list[tuple[str, dict[str, Any]]] = []
    for key, state in records:
        if existing_topics(state) and not force:
            skipped_already_tagged += 1
            continue
        if not has_classifiable_text(state):
            skipped_empty += 1
            continue
        candidates.append((key, state))
    if limit is not None:
        candidates = candidates[:limit]

    tagged = 0

    def note(message: str) -> None:
        if progress is not None:
            progress(message)

    def complete_one(key: str, state: dict[str, Any], topics: tuple[str, ...]) -> None:
        nonlocal tagged
        if not dry_run:
            try:
                current = _read_state(output, key)
                if current != state:
                    raise TopicClassificationError(
                        "state changed during classification; rerun to classify the newer state"
                    )
                output._store.put(
                    key,
                    _json_bytes(_updated_state(current, topics, output._clock())),
                    content_type="application/json",
                    cache_control="no-store",
                )
            except Exception as exc:
                fail_one(key, state, exc)
                return
        tagged += 1
        note(f"tagged {_state_label(key, state)}: {', '.join(topics)}")

    def fail_one(key: str, state: dict[str, Any], exc: Exception) -> None:
        failures.append(f"{_state_label(key, state)}: {exc}")
        note(f"failed {_state_label(key, state)}: {exc}")

    if concurrency == 1:
        for key, state in candidates:
            try:
                topics = classifier.classify(state)
            except Exception as exc:
                fail_one(key, state, exc)
            else:
                complete_one(key, state, topics)
    else:
        executor = ThreadPoolExecutor(max_workers=concurrency)
        try:
            futures = {
                executor.submit(classifier.classify, state): (key, state)
                for key, state in candidates
            }
            for future in as_completed(futures):
                key, state = futures[future]
                try:
                    topics = future.result()
                except Exception as exc:
                    fail_one(key, state, exc)
                else:
                    complete_one(key, state, topics)
        except BaseException:
            executor.shutdown(wait=False, cancel_futures=True)
            raise
        else:
            executor.shutdown(wait=True)

    rebuilt = False
    if (tagged or pending_rebuild) and not dry_run and not no_rebuild:
        output.rebuild()
        rebuilt = True
        note("archive rebuilt")
    return TopicBackfillResult(
        output_name=output.name,
        scanned=len(keys),
        skipped_already_tagged=skipped_already_tagged,
        skipped_empty=skipped_empty,
        tagged=tagged,
        failed=len(failures),
        rebuilt=rebuilt,
        failures=tuple(failures),
    )
