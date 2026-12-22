# SPDX-License-Identifier: AGPL-3.0-only
"""Offline tests for the legacy sermon import helpers (ADR 0007 PR 4):
duration/CSV parsing, HEAD-verification failure matrix, legacy prefix listing,
public URL resolution, and re-import editing state."""

import json
from collections.abc import Callable
from datetime import UTC, date, datetime

import pytest

from georg.core.config import OutputConfig
from georg.core.errors import ModuleError
from georg.modules.outputs.static_archive.importing import (
    is_audio_key,
    legacy_public_url,
    parse_csv_rows,
    parse_duration_ms,
    parse_jsonl_rows,
    redirect_csv,
    url_safety_error,
    verify_audio_url,
)
from georg.modules.outputs.static_archive.output import (
    ExternalSermonImport,
    StaticArchiveOutput,
)

from .test_static_archive import FakeS3, fixed_clock


def make_output(store: FakeS3, **options: object) -> StaticArchiveOutput:
    opts = {
        "bucket": "sermons-bucket",
        "region": "us-east-2",
        "base_url": "https://sermons.example.org",
        "church_name": "Example Church",
        "archive_title": "Sermon Archive",
        "accent": "#354f8c",
        **options,
    }

    def offline_http_get(
        url: str, headers: dict[str, str], timeout: float
    ) -> tuple[int, dict[str, str], bytes]:
        raise OSError("offline test")

    config = OutputConfig(
        name="archive",
        type="static_archive",
        options=opts,
        renditions=("sermon",),
        transcript=True,
    )
    return StaticArchiveOutput(config, store=store, clock=fixed_clock, http_get=offline_http_get)


# ----- duration parsing ---------------------------------------------------


def test_parse_duration_seconds() -> None:
    assert parse_duration_ms("90") == 90_000


def test_parse_duration_mm_ss() -> None:
    assert parse_duration_ms("32:45") == (32 * 60 + 45) * 1000
    assert parse_duration_ms("5:03") == 303_000


def test_parse_duration_hh_mm_ss() -> None:
    assert parse_duration_ms("1:02:03") == (3600 + 120 + 3) * 1000


def test_parse_duration_empty_is_none() -> None:
    assert parse_duration_ms("") is None
    assert parse_duration_ms("  ") is None


@pytest.mark.parametrize("bad", ["abc", "1:99", "1:2:3:4", "-5", "12:6"])
def test_parse_duration_rejects_garbage(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_duration_ms(bad)


# ----- CSV parsing ---------------------------------------------------------


def test_parse_csv_full_columns() -> None:
    text = (
        "url,date,title,preacher,series,scripture,summary,duration\n"
        "https://legacy.example.org/a.mp3,2015-03-01,First,Rev. A,Lent,John 1:1,A summary,32:45\n"
    )
    rows, errors = parse_csv_rows(text)
    assert errors == []
    assert len(rows) == 1
    row = rows[0]
    assert row.url == "https://legacy.example.org/a.mp3"
    assert row.date == "2015-03-01"
    assert row.title == "First"
    assert row.preacher == "Rev. A"
    assert row.series == "Lent"
    assert row.scripture == "John 1:1"
    assert row.summary == "A summary"
    assert row.duration == "32:45"


def test_parse_csv_minimal_columns() -> None:
    rows, errors = parse_csv_rows(
        "url,date,title\nhttps://legacy.example.org/a.mp3,2015-03-01,First\n"
    )
    assert errors == []
    assert rows[0].preacher == ""
    assert rows[0].duration == ""


def test_parse_csv_requires_core_columns() -> None:
    rows, errors = parse_csv_rows("foo,bar\n1,2\n")
    assert rows == []
    assert errors


def test_parse_csv_empty() -> None:
    rows, errors = parse_csv_rows("")
    assert rows == []
    assert errors


def test_parse_csv_quoted_commas() -> None:
    text = (
        "url,date,title,summary\n"
        'https://x.example.org/a.mp3,2015-03-01,"Title, with comma","A, B"\n'
    )
    rows, errors = parse_csv_rows(text)
    assert errors == []
    assert rows[0].title == "Title, with comma"
    assert rows[0].summary == "A, B"


# ----- URL safety ----------------------------------------------------------


def test_url_safety_accepts_public_https() -> None:
    assert url_safety_error("https://files.example.org/audio/a.mp3") is None


@pytest.mark.parametrize(
    "url",
    [
        "http://files.example.org/a.mp3",
        "ftp://files.example.org/a.mp3",
        "not-a-url",
        "https://localhost/a.mp3",
        "https://127.0.0.1/a.mp3",
        "https://10.0.0.4/a.mp3",
        "https://192.168.1.8/a.mp3",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/a.mp3",
    ],
)
def test_url_safety_rejects_non_https_and_ssrf(url: str) -> None:
    assert url_safety_error(url) is not None


def test_url_safety_rejects_georg_managed() -> None:
    managed = ("https://sermons.example.org/assets/",)
    assert (
        url_safety_error(
            "https://sermons.example.org/assets/media/abc.mp3", managed_prefixes=managed
        )
        is not None
    )
    assert url_safety_error("https://cdn.elsewhere.org/abc.mp3", managed_prefixes=managed) is None


# ----- HEAD verification matrix -------------------------------------------


def fake_head(
    status: int = 200, headers: dict[str, str] | None = None
) -> Callable[[str, float], tuple[int, dict[str, str]]]:
    def head(url: str, timeout: float) -> tuple[int, dict[str, str]]:
        return status, dict(headers or {})

    return head


GOOD_HEADERS = {"Content-Length": "123456", "Content-Type": "audio/mpeg"}


def test_verify_happy_path() -> None:
    result = verify_audio_url(
        "https://files.example.org/a.mp3", head_fn=fake_head(200, GOOD_HEADERS)
    )
    assert result == (123456, "audio/mpeg")


def test_verify_accepts_206() -> None:
    result = verify_audio_url(
        "https://files.example.org/a.mp3", head_fn=fake_head(206, GOOD_HEADERS)
    )
    assert result == (123456, "audio/mpeg")


def test_verify_rejects_404() -> None:
    result = verify_audio_url("https://files.example.org/a.mp3", head_fn=fake_head(404, {}))
    assert isinstance(result, str)
    assert "404" in result


def test_verify_rejects_missing_content_length() -> None:
    result = verify_audio_url(
        "https://files.example.org/a.mp3",
        head_fn=fake_head(200, {"Content-Type": "audio/mpeg"}),
    )
    assert isinstance(result, str)
    assert "Content-Length" in result


def test_verify_rejects_zero_content_length() -> None:
    result = verify_audio_url(
        "https://files.example.org/a.mp3",
        head_fn=fake_head(200, {"Content-Length": "0", "Content-Type": "audio/mpeg"}),
    )
    assert isinstance(result, str)


def test_verify_rejects_non_audio_type() -> None:
    result = verify_audio_url(
        "https://files.example.org/a.mp3",
        head_fn=fake_head(200, {"Content-Length": "100", "Content-Type": "text/html"}),
    )
    assert isinstance(result, str)
    assert "not audio" in result


def test_verify_rejects_non_https_before_head() -> None:
    called: list[str] = []

    def head(url: str, timeout: float) -> tuple[int, dict[str, str]]:
        called.append(url)
        return 200, GOOD_HEADERS

    result = verify_audio_url("http://files.example.org/a.mp3", head_fn=head)
    assert isinstance(result, str)
    assert called == []


def test_verify_rejects_ssrf_before_head() -> None:
    called: list[str] = []

    def head(url: str, timeout: float) -> tuple[int, dict[str, str]]:
        called.append(url)
        return 200, GOOD_HEADERS

    result = verify_audio_url("https://169.254.169.254/meta", head_fn=head)
    assert isinstance(result, str)
    assert called == []


def test_verify_handles_head_exception() -> None:
    def head(url: str, timeout: float) -> tuple[int, dict[str, str]]:
        raise OSError("connection refused")

    result = verify_audio_url("https://files.example.org/a.mp3", head_fn=head)
    assert isinstance(result, str)
    assert "failed" in result.lower()


# ----- misc helpers --------------------------------------------------------


def test_is_audio_key() -> None:
    assert is_audio_key("audio/2015/sermon.MP3")
    assert is_audio_key("x.m4a")
    assert not is_audio_key("notes.txt")
    assert not is_audio_key("folder/")


def test_legacy_public_url() -> None:
    assert (
        legacy_public_url("https://podcast-files.example.org/", "audio/a.mp3")
        == "https://podcast-files.example.org/audio/a.mp3"
    )
    assert (
        legacy_public_url("https://podcast-files.example.org", "audio/a.mp3")
        == "https://podcast-files.example.org/audio/a.mp3"
    )


# ----- module: listing & re-import editing ----------------------------------


def test_list_legacy_audio_filters_and_paginates() -> None:
    store = FakeS3()
    store.objects["audio/2015/a.mp3"] = b"a"
    store.objects["audio/2015/b.mp3"] = b"bb"
    store.objects["audio/2015/c.mp3"] = b"ccc"
    store.objects["audio/notes.txt"] = b"not audio"
    store.objects["audio/folder/"] = b""
    store.objects["assets/media/managed.mp3"] = b"managed"  # managed keyspace (no prefix)
    store.objects["_meta/publications/x.json"] = b"{}"
    output = make_output(store, prefix="")
    page, total = output.list_legacy_audio("audio/", offset=0, limit=2)
    assert total == 3
    assert [obj.key for obj in page] == ["audio/2015/a.mp3", "audio/2015/b.mp3"]
    assert page[0].size == 1
    page2, _ = output.list_legacy_audio("audio/", offset=2, limit=2)
    assert [obj.key for obj in page2] == ["audio/2015/c.mp3"]


def test_list_legacy_audio_excludes_managed_prefix() -> None:
    store = FakeS3()
    store.objects["georg/assets/media/x.mp3"] = b"managed"
    store.objects["audio/a.mp3"] = b"a"
    output = make_output(store, prefix="georg/")
    # Even listing a prefix overlapping Georg's managed space excludes it.
    _objects, total = output.list_legacy_audio("georg/", offset=0, limit=10)
    assert total == 0
    _objects, total = output.list_legacy_audio("audio/", offset=0, limit=10)
    assert total == 1


def test_list_legacy_audio_rejects_malformed_prefix() -> None:
    output = make_output(FakeS3())
    with pytest.raises(ModuleError):
        output.list_legacy_audio("")
    with pytest.raises(ModuleError):
        output.list_legacy_audio("../secrets/")
    with pytest.raises(ModuleError):
        output.list_legacy_audio("a//b/")


def import_item(**overrides: object) -> ExternalSermonImport:
    values = {
        "legacy_id": "audio/2015/first.mp3",
        "service_date": date(2015, 3, 1),
        "title": "First Legacy",
        "url": "https://podcast-files.example.org/audio/2015/first.mp3",
        "size": 12345,
        "mime": "audio/mpeg",
    }
    values.update(overrides)
    return ExternalSermonImport(**values)  # type: ignore[arg-type]


def test_imported_legacy_sermons_roundtrip_for_editing() -> None:
    store = FakeS3()
    output = make_output(store)
    output.import_external_sermons(
        [
            import_item(
                preacher="Rev. A",
                series="Lent",
                scripture=("John 1:1",),
                summary="A summary",
                duration_ms=60000,
                key="audio/2015/first.mp3",
            )
        ]
    )
    rows = output.imported_legacy_sermons()
    assert len(rows) == 1
    row = rows[0]
    assert row["legacy_id"] == "audio/2015/first.mp3"
    assert row["url"] == "https://podcast-files.example.org/audio/2015/first.mp3"
    assert row["title"] == "First Legacy"
    assert row["preacher"] == "Rev. A"
    assert row["series"] == "Lent"
    assert row["scripture"] == "John 1:1"
    assert row["summary"] == "A summary"
    assert row["duration_ms"] == 60000
    assert row["size"] == 12345
    assert row["service_date"] == "2015-03-01"
    assert row["page_url"] is not None


def test_imported_legacy_sermons_excludes_native_and_withdrawn() -> None:
    store = FakeS3()
    output = make_output(store)
    output.import_external_sermons([import_item()])
    pub_key = output.import_publication_key("audio/2015/first.mp3")
    output.unpublish(pub_key)
    assert output.imported_legacy_sermons() == []


def test_legacy_public_url_encodes_spaces_and_delimiters() -> None:
    url = legacy_public_url("https://podcast-files.example.org", "audio/2015/Easter Sunday?.mp3")
    assert url == "https://podcast-files.example.org/audio/2015/Easter%20Sunday%3F.mp3"
    assert " " not in url
    assert "?" not in url


def test_imported_legacy_id_survives_church_rename() -> None:
    """A church rename must not corrupt ids of sermons imported under the old name."""
    store = FakeS3()
    output = make_output(store, church_name="Old Church Name")
    output.import_external_sermons([import_item(key="audio/2015/first.mp3")])
    # The same bucket, later read by an instance configured with the new church name.
    renamed = make_output(store, church_name="New Church Name")
    rows = renamed.imported_legacy_sermons()
    assert len(rows) == 1
    assert rows[0]["legacy_id"] == "audio/2015/first.mp3"


# ----- bulk JSONL parsing and redirects -------------------------------------


def test_parse_jsonl_text_only_full_metadata() -> None:
    line = (
        '{"date":"2010-05-02","title":"Text Only","preacher":"Rev. B",'
        '"series":"Easter","occasion":"Morning","scripture":["John 1:1","Psalm 23"],'
        '"topics":["Resurrection","Hope"],'
        '"summary":"Summary","transcript_markdown":"First paragraph.\\n\\nSecond paragraph.",'
        '"published_at":"2010-05-02T15:00:00Z","feed_guid":"https://legacy.example.org/sermons/text-only/",'
        '"source_paths":["/sermons/text-only/"],"legacy_id":"legacy-1"}'
    )
    rows, errors = parse_jsonl_rows(line + "\n")
    assert errors == []
    assert len(rows) == 1
    row = rows[0]
    assert row.url is None and row.size is None and row.mime is None
    assert row.scripture == ("John 1:1", "Psalm 23")
    assert row.topics == ("Resurrection", "Hope")
    assert row.transcript_markdown == "First paragraph.\n\nSecond paragraph."
    assert row.published_at is not None
    assert row.feed_guid == "https://legacy.example.org/sermons/text-only/"
    assert row.source_paths == ("/sermons/text-only/",)


def test_parse_jsonl_audio_fields_and_durations() -> None:
    rows, errors = parse_jsonl_rows(
        '{"date":"2011-01-02","title":"Audio","url":"https://files.example.org/a.mp3",'
        '"size":123,"mime":"audio/mpeg","duration":"1:02:03","key":"a.mp3",'
        '"source_path":"/old/audio/"}\n'
    )
    assert errors == []
    assert rows[0].duration_ms == 3_723_000
    assert rows[0].size == 123
    assert rows[0].source_paths == ("/old/audio/",)


def test_parse_jsonl_blank_title_is_allowed() -> None:
    rows, errors = parse_jsonl_rows(
        '{"date":"2011-01-02","title":"","occasion":"Epiphany","topics":"Light"}\n'
    )
    assert errors == []
    assert rows[0].title is None
    assert rows[0].occasion == "Epiphany"
    assert rows[0].topics == ("Light",)


def test_parse_jsonl_blank_same_day_rows_get_distinct_fallback_ids() -> None:
    text = (
        '{"date":"2011-01-02","title":"","occasion":"Morning"}\n'
        '{"date":"2011-01-02","title":"","occasion":"Evening"}\n'
    )
    rows, errors = parse_jsonl_rows(text)
    assert errors == []
    assert rows[0].legacy_id != rows[1].legacy_id


def test_parse_jsonl_deterministic_legacy_id_fallback() -> None:
    text = '{"date":"2011-01-02","title":"Same Title"}\n' * 2
    rows, errors = parse_jsonl_rows(text)
    assert errors == []
    assert rows[0].legacy_id == rows[1].legacy_id
    assert rows[0].legacy_id.startswith("same-title-")


def test_parse_jsonl_handles_over_one_thousand_rows() -> None:
    text = "".join(
        json.dumps(
            {
                "date": "2011-01-02",
                "title": f"Sermon {index}",
                "transcript_markdown": "line one\nline two",
            }
        )
        + "\n"
        for index in range(1100)
    )
    rows, errors = parse_jsonl_rows(text)
    assert errors == []
    assert len(rows) == 1100
    assert rows[-1].transcript_markdown == "line one\nline two"


def test_parse_jsonl_reports_line_errors() -> None:
    rows, errors = parse_jsonl_rows(
        '{"date":"2011-01-02","title":"ok"}\n{"date":"bad","title":"bad date"}\nnot json\n'
    )
    assert len(rows) == 1
    assert len(errors) == 2
    assert errors[0].startswith("line 2:")
    assert errors[1].startswith("line 3:")


def test_redirect_csv_is_deterministic_and_sorted() -> None:
    first = redirect_csv([("/b/", "https://x/b"), ("/a/", "https://x/a"), ("/a/", "https://x/a")])
    assert first == redirect_csv([("/a/", "https://x/a"), ("/b/", "https://x/b")])
    assert first == "source_path,target_url\n/a/,https://x/a\n/b/,https://x/b\n"


# ----- text-only external import state --------------------------------------


def test_import_text_only_legacy_sermon_renders_without_audio() -> None:
    store = FakeS3()
    output = make_output(store)
    refs = output.import_external_sermons(
        [
            import_item(
                url=None,
                size=None,
                mime=None,
                legacy_id="text-only-1",
                transcript_markdown="A complete legacy transcript.",
                preacher="Rev. Text",
            )
        ]
    )
    assert refs[0].url is not None
    state_key = next(k for k in store.objects if k.startswith("_meta/publications/"))
    state = json.loads(store.objects[state_key])
    assert state["audio"] is None
    assert state["transcript_markdown"] == "A complete legacy transcript."
    page = store.objects[state["canonical_path"] + "index.html"].decode()
    assert "<audio" not in page
    assert "A complete legacy transcript." in page
    feed = store.objects["feed.xml"].decode()
    assert "Text Only" not in feed and "First Legacy" not in feed
    catalog = json.loads(store.objects["catalog.json"])
    assert catalog["sermons"][0]["audio_url"] is None
    latest = json.loads(store.objects["latest.json"])
    assert latest["sermon"]["audio_url"] is None
    assert latest["sermon"]["transcript"] == "A complete legacy transcript."
    assert "First Legacy" in store.objects["index.html"].decode()


@pytest.mark.parametrize(
    "overrides",
    [
        {"url": "https://files.example.org/a.mp3", "size": None, "mime": None},
        {"url": None, "size": 100, "mime": "audio/mpeg"},
        {"url": "https://files.example.org/a.mp3", "size": 100, "mime": None},
    ],
)
def test_partial_audio_spec_is_rejected_without_writes(overrides: dict[str, object]) -> None:
    store = FakeS3()
    output = make_output(store)
    with pytest.raises(ModuleError):
        output.import_external_sermons([import_item(**overrides)])
    assert store.objects == {}


def test_import_preserves_feed_guid_author_and_historical_pubdate() -> None:
    store = FakeS3()
    output = make_output(store)
    output.import_external_sermons(
        [
            import_item(
                preacher="Rev. Podcast",
                published_at=datetime(2008, 4, 6, 15, 30, tzinfo=UTC),
                feed_guid="https://legacy.example.org/sermons/first/",
            )
        ]
    )
    feed = store.objects["feed.xml"].decode()
    assert '<guid isPermaLink="true">https://legacy.example.org/sermons/first/</guid>' in feed
    assert "<itunes:author>Rev. Podcast</itunes:author>" in feed
    assert "Sun, 06 Apr 2008 15:30:00" in feed


def test_browser_style_reimport_preserves_bulk_metadata() -> None:
    store = FakeS3()
    output = make_output(store)
    output.import_external_sermons(
        [
            import_item(
                occasion="Christmas Eve",
                transcript_markdown="Imported transcript",
                feed_guid="https://legacy.example.org/episode/1",
            )
        ]
    )
    output.import_external_sermons([import_item()])
    state_key = next(k for k in store.objects if k.startswith("_meta/publications/"))
    state = json.loads(store.objects[state_key])
    assert state["metadata"]["occasion"] == "Christmas Eve"
    assert state["transcript_markdown"] == "Imported transcript"
    assert state["feed_guid"] == "https://legacy.example.org/episode/1"


def test_reimport_keeps_first_published_and_updates_transcript() -> None:
    store = FakeS3()
    output = make_output(store)
    first = import_item(
        transcript_markdown="Old transcript",
        published_at=datetime(2008, 4, 6, 15, 30, tzinfo=UTC),
    )
    output.import_external_sermons([first])
    state_key = next(k for k in store.objects if k.startswith("_meta/publications/"))
    before = json.loads(store.objects[state_key])
    output.import_external_sermons(
        [
            import_item(
                transcript_markdown="New transcript", published_at=datetime(2009, 1, 1, tzinfo=UTC)
            )
        ]
    )
    after = json.loads(store.objects[state_key])
    assert after["first_published_at"] == before["first_published_at"]
    assert after["transcript_markdown"] == "New transcript"
    assert after["canonical_path"] == before["canonical_path"]
