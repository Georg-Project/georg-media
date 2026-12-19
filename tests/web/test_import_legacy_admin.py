# SPDX-License-Identifier: AGPL-3.0-only
"""Admin UI tests for the legacy sermon import wizard (ADR 0007 PR 4): browse,
CSV preview, HEAD-verified commit, idempotent re-import, RBAC and CSRF."""

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from test_static_archive_admin import _config, _create_archive, _csrf, _login

from georg.core.config import GeorgConfig
from georg.core.secrets import SECRETS_KEY_ENV, generate_key
from georg.db.engine import session_factory
from georg.db.module_store import load_effective_config
from georg.db.repositories import UserRepository
from georg.jobs.queue import JobQueue
from georg.modules.outputs.static_archive import output as output_module
from georg.pipeline.service import IMPORT_LEGACY, import_legacy_sermons
from georg.storage.local import LocalStore
from georg.web import create_app
from georg.web import import_legacy as import_web
from georg.web.auth import hash_password

PASSWORD = "correct horse battery"


class FakeS3:
    """In-memory object store recording every write and delete key."""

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


GOOD_HEADERS = {"Content-Length": "987654", "Content-Type": "audio/mpeg"}


@pytest.fixture
def env(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[
    tuple[TestClient, Engine, GeorgConfig, FakeS3, dict[str, tuple[int, dict[str, str]]]]
]:
    monkeypatch.setenv(SECRETS_KEY_ENV, generate_key())
    cfg = _config(tmp_path)
    sessions = session_factory(engine)
    with sessions.begin() as s:
        users = UserRepository(s)
        users.add("root", hash_password(PASSWORD), "admin")
        users.add("view", hash_password(PASSWORD), "viewer")

    store = FakeS3()
    monkeypatch.setattr(output_module, "default_store", lambda **kwargs: store)

    head_responses: dict[str, tuple[int, dict[str, str]]] = {}

    def fake_head(url: str, timeout: float) -> tuple[int, dict[str, str]]:
        if url in head_responses:
            return head_responses[url]
        return 404, {}

    monkeypatch.setattr(import_web, "http_head", fake_head)

    local = LocalStore(tmp_path / "artifacts")
    app = create_app(
        cfg, engine, secret_key="test-session-secret", store=local, queue=JobQueue(engine)
    )
    with TestClient(app) as client:
        yield client, engine, cfg, store, head_responses


def _create(env: tuple[Any, ...], **overrides: Any) -> None:
    client = env[0]
    _login(client, "root")
    _create_archive(client, **overrides)


def _commit_rows(rows: list[dict[str, str]], token: str) -> dict[str, Any]:
    """Flatten rows into repeated form fields matching the wizard's row inputs."""
    data: dict[str, Any] = {
        "csrf_token": token,
        "action": "commit",
        "row_include": [],
        "row_legacy_id": [],
        "row_key": [],
        "row_url": [],
        "row_date": [],
        "row_title": [],
        "row_preacher": [],
        "row_series": [],
        "row_scripture": [],
        "row_summary": [],
        "row_duration": [],
    }
    for index, row in enumerate(rows):
        if row.get("include", "1"):
            data["row_include"].append(str(index))
        data["row_legacy_id"].append(row["legacy_id"])
        data["row_key"].append(row.get("key", ""))
        data["row_url"].append(row["url"])
        data["row_date"].append(row["date"])
        data["row_title"].append(row["title"])
        data["row_preacher"].append(row.get("preacher", ""))
        data["row_series"].append(row.get("series", ""))
        data["row_scripture"].append(row.get("scripture", ""))
        data["row_summary"].append(row.get("summary", ""))
        data["row_duration"].append(row.get("duration", ""))
    return data


def _wizard_token(client: TestClient) -> str:
    page = client.get("/admin/inputs-outputs/outputs/archive/import-legacy")
    assert page.status_code == 200, page.text[:1000]
    return _csrf(page.text)


def _run_import_job(engine: Engine, cfg: GeorgConfig, name: str = "archive") -> None:
    sessions = session_factory(engine)
    effective, _fp = load_effective_config(cfg, sessions)
    jobs = [j for j in JobQueue(engine).list() if j.kind == IMPORT_LEGACY]
    assert len(jobs) == 1
    import_legacy_sermons(effective, sessions, name, jobs[0].payload["items"])


# ----- auth / CSRF ---------------------------------------------------------


def test_non_admin_rejected(env: tuple[Any, ...]) -> None:
    client = env[0]
    _create(env)
    _login(client, "view")
    resp = client.get("/admin/inputs-outputs/outputs/archive/import-legacy")
    assert resp.status_code == 403


def test_anonymous_redirected_to_login(env: tuple[Any, ...]) -> None:
    client = env[0]
    _create(env)
    client.cookies.clear()
    resp = client.get("/admin/inputs-outputs/outputs/archive/import-legacy", follow_redirects=False)
    assert resp.status_code in (303, 307)
    assert "/login" in resp.headers["location"]


def test_csrf_required(env: tuple[Any, ...]) -> None:
    client = env[0]
    _create(env)
    resp = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data={"action": "commit"},
    )
    assert resp.status_code == 403


def test_unknown_output_404(env: tuple[Any, ...]) -> None:
    client = env[0]
    _create(env)
    resp = client.get("/admin/inputs-outputs/outputs/nope/import-legacy")
    assert resp.status_code == 404


# ----- browse mode ----------------------------------------------------------


def test_browse_lists_legacy_audio(env: tuple[Any, ...]) -> None:
    client, _engine, _cfg, store, _heads = env
    _create(env, opt_legacy_base_url="https://podcast-files.example.org")
    store.objects["audio/2015/first-sermon.mp3"] = b"aaa"
    store.objects["audio/2015/second_sermon.mp3"] = b"bbbb"
    store.objects["audio/notes.txt"] = b"not audio"
    page = client.get("/admin/inputs-outputs/outputs/archive/import-legacy?prefix=audio/")
    assert page.status_code == 200
    assert "audio/2015/first-sermon.mp3" in page.text
    assert "audio/2015/second_sermon.mp3" in page.text
    assert "notes.txt" not in page.text
    # Public URLs resolve by joining the configured legacy base URL.
    assert "https://podcast-files.example.org/audio/2015/first-sermon.mp3" in page.text
    # Filenames prefill editable titles.
    assert 'value="first sermon"' in page.text or "first sermon" in page.text


def test_browse_without_legacy_base_url_explains(env: tuple[Any, ...]) -> None:
    client = env[0]
    _create(env)  # no legacy_base_url configured
    page = client.get("/admin/inputs-outputs/outputs/archive/import-legacy")
    assert "Legacy base URL is not configured" in page.text


def test_browse_never_lists_managed_keys(env: tuple[Any, ...]) -> None:
    client, _engine, _cfg, store, _heads = env
    _create(env, opt_legacy_base_url="https://podcast-files.example.org")
    store.objects["assets/media/deadbeef.mp3"] = b"managed"
    store.objects["other/legacy.mp3"] = b"legacy"
    page = client.get("/admin/inputs-outputs/outputs/archive/import-legacy?prefix=assets/")
    assert "deadbeef" not in page.text
    assert "No audio objects" in page.text


# ----- CSV mode -------------------------------------------------------------


def test_csv_preview_renders_editable_rows(env: tuple[Any, ...]) -> None:
    client = env[0]
    _create(env)
    token = _wizard_token(client)
    csv_text = (
        "url,date,title,preacher,series,scripture,summary,duration\n"
        "https://old.example.org/easter.mp3,2015-04-05,Easter,Rev. B,,John 20,He is risen,41:30\n"
    )
    resp = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data={"csrf_token": token, "action": "preview_csv", "csv_text": csv_text},
    )
    assert resp.status_code == 200, resp.text[:1000]
    assert "https://old.example.org/easter.mp3" in resp.text
    assert 'value="Easter"' in resp.text
    assert 'value="2015-04-05"' in resp.text
    assert 'value="41:30"' in resp.text


def test_csv_upload_file(env: tuple[Any, ...]) -> None:
    client = env[0]
    _create(env)
    token = _wizard_token(client)
    csv_text = "url,date,title\nhttps://old.example.org/x.mp3,2016-01-03,Uploaded\n"
    resp = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data={"csrf_token": token, "action": "preview_csv"},
        files={"csv_file": ("sermons.csv", csv_text.encode(), "text/csv")},
    )
    assert resp.status_code == 200
    assert 'value="Uploaded"' in resp.text


def test_csv_missing_columns_rejected(env: tuple[Any, ...]) -> None:
    client = env[0]
    _create(env)
    token = _wizard_token(client)
    resp = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data={"csrf_token": token, "action": "preview_csv", "csv_text": "foo,bar\n1,2\n"},
    )
    assert resp.status_code == 400
    assert "url,date,title" in resp.text


# ----- commit ---------------------------------------------------------------


def _happy_row(**overrides: str) -> dict[str, str]:
    row = {
        "legacy_id": "audio/2015/first.mp3",
        "key": "audio/2015/first.mp3",
        "url": "https://podcast-files.example.org/audio/2015/first.mp3",
        "date": "2015-03-01",
        "title": "First Legacy",
        "preacher": "Rev. A",
        "series": "Lent",
        "scripture": "John 1:1",
        "summary": "A summary",
        "duration": "32:45",
    }
    row.update(overrides)
    return row


def test_commit_enqueues_and_job_imports(env: tuple[Any, ...]) -> None:
    client, engine, cfg, store, heads = env
    _create(env, opt_legacy_base_url="https://podcast-files.example.org")
    url = "https://podcast-files.example.org/audio/2015/first.mp3"
    heads[url] = (200, GOOD_HEADERS)
    token = _wizard_token(client)
    resp = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data=_commit_rows([_happy_row()], token),
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text[:2000]
    jobs = [j for j in JobQueue(engine).list() if j.kind == IMPORT_LEGACY]
    assert len(jobs) == 1
    item = jobs[0].payload["items"][0]
    assert item["legacy_id"] == "audio/2015/first.mp3"
    assert item["size"] == 987654
    assert item["mime"] == "audio/mpeg"
    assert item["duration_ms"] == (32 * 60 + 45) * 1000
    assert item["scripture"] == ["John 1:1"]

    # The background job writes the schema-v2 state and rebuilds the archive.
    assert not any(key.startswith("_meta/publications/") for key in store.objects)
    _run_import_job(engine, cfg)
    state_keys = [key for key in store.objects if key.startswith("_meta/publications/")]
    assert len(state_keys) == 1
    assert "feed.xml" in store.objects
    feed = store.objects["feed.xml"].decode()
    assert url in feed
    assert 'length="987654"' in feed
    assert "First Legacy" in feed
    # No audio bytes were copied anywhere.
    assert not any(key.startswith("assets/media/") for key in store.objects)


def test_commit_head_failure_zero_writes(env: tuple[Any, ...]) -> None:
    client, engine, _cfg, store, heads = env
    _create(env)
    good = "https://podcast-files.example.org/good.mp3"
    bad = "https://podcast-files.example.org/missing.mp3"
    heads[good] = (200, GOOD_HEADERS)
    heads[bad] = (404, {})
    token = _wizard_token(client)
    rows = [
        _happy_row(legacy_id="a", url=good, title="Good"),
        _happy_row(legacy_id="b", url=bad, title="Bad"),
    ]
    resp = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data=_commit_rows(rows, token),
    )
    assert resp.status_code == 400
    assert "404" in resp.text
    # Zero partial writes: no job enqueued, nothing in the store.
    assert [j for j in JobQueue(engine).list() if j.kind == IMPORT_LEGACY] == []
    assert store.objects == {}


def test_commit_rejects_ssrf_url(env: tuple[Any, ...]) -> None:
    client, engine, _cfg, store, _heads = env
    _create(env)
    token = _wizard_token(client)
    rows = [_happy_row(url="https://169.254.169.254/latest/meta-data")]
    resp = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data=_commit_rows(rows, token),
    )
    assert resp.status_code == 400
    assert "non-public IP" in resp.text
    assert store.objects == {}
    assert [j for j in JobQueue(engine).list() if j.kind == IMPORT_LEGACY] == []


def test_commit_rejects_non_audio_content_type(env: tuple[Any, ...]) -> None:
    client, _engine, _cfg, store, heads = env
    _create(env)
    url = "https://podcast-files.example.org/page.mp3"
    heads[url] = (200, {"Content-Length": "100", "Content-Type": "text/html"})
    token = _wizard_token(client)
    resp = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data=_commit_rows([_happy_row(url=url)], token),
    )
    assert resp.status_code == 400
    assert "not audio" in resp.text
    assert store.objects == {}


def test_commit_requires_date_and_title(env: tuple[Any, ...]) -> None:
    client, _engine, _cfg, store, _heads = env
    _create(env)
    token = _wizard_token(client)
    resp = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data=_commit_rows([_happy_row(date="")], token),
    )
    assert resp.status_code == 400
    assert "service date is required" in resp.text
    resp = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data=_commit_rows([_happy_row(title="")], token),
    )
    assert resp.status_code == 400
    assert "title is required" in resp.text
    assert store.objects == {}


def test_commit_rejects_bad_duration(env: tuple[Any, ...]) -> None:
    client, _engine, _cfg, store, _heads = env
    _create(env)
    token = _wizard_token(client)
    resp = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data=_commit_rows([_happy_row(duration="abc")], token),
    )
    assert resp.status_code == 400
    assert store.objects == {}


def test_commit_rejects_georg_managed_url(env: tuple[Any, ...]) -> None:
    client, _engine, _cfg, store, heads = env
    _create(env)
    url = "https://sermons.example.org/assets/media/deadbeef.mp3"
    heads[url] = (200, GOOD_HEADERS)  # even a reachable managed URL is rejected
    token = _wizard_token(client)
    resp = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data=_commit_rows([_happy_row(url=url)], token),
    )
    assert resp.status_code == 400
    assert "Georg-managed" in resp.text
    assert store.objects == {}


# ----- re-import editing ----------------------------------------------------


def test_reimport_edits_metadata_idempotently(env: tuple[Any, ...]) -> None:
    client, engine, cfg, store, heads = env
    _create(env, opt_legacy_base_url="https://podcast-files.example.org")
    url = "https://podcast-files.example.org/audio/2015/first.mp3"
    heads[url] = (206, GOOD_HEADERS)
    token = _wizard_token(client)
    resp = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data=_commit_rows([_happy_row()], token),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    _run_import_job(engine, cfg)
    state_count = len([k for k in store.objects if k.startswith("_meta/publications/")])
    assert state_count == 1

    # The wizard now shows the imported sermon for editing.
    page = client.get("/admin/inputs-outputs/outputs/archive/import-legacy")
    assert page.status_code == 200
    assert "Already imported" in page.text
    assert 'value="First Legacy"' in page.text

    # Edit metadata and re-import: one state, updated title, same slug, no dupes.
    # Clear the queue row so the second import can enqueue.
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text("DELETE FROM jobs"))
    token = _wizard_token(client)
    edited = _happy_row(title="Corrected Title", preacher="Rev. Smith")
    resp = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data=_commit_rows([edited], token),
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text[:2000]
    _run_import_job(engine, cfg)
    state_keys = [k for k in store.objects if k.startswith("_meta/publications/")]
    assert len(state_keys) == 1
    import json

    state = json.loads(store.objects[state_keys[0]])
    assert state["metadata"]["title"] == "Corrected Title"
    assert state["metadata"]["preacher"] == "Rev. Smith"
    feed = store.objects["feed.xml"].decode()
    assert "Corrected Title" in feed
    assert feed.count(url) >= 1
    # Still no audio copies anywhere.
    assert not any(key.startswith("assets/media/") for key in store.objects)


def test_imported_rows_unchecked_by_default_not_required(env: tuple[Any, ...]) -> None:
    """Unchecked rows are skipped entirely, even when malformed."""
    client, engine, _cfg, store, heads = env
    _create(env)
    url = "https://podcast-files.example.org/audio/2015/first.mp3"
    heads[url] = (200, GOOD_HEADERS)
    token = _wizard_token(client)
    rows = [_happy_row(include="", url="not-even-https-but-unchecked")]
    rows[0]["include"] = ""
    resp = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data=_commit_rows(rows, token),
        follow_redirects=False,
    )
    # Nothing selected → redirect with a flash, no writes, no job.
    assert resp.status_code == 303
    assert store.objects == {}
    assert [j for j in JobQueue(engine).list() if j.kind == IMPORT_LEGACY] == []


def test_distinct_batches_both_enqueue(env: tuple[Any, ...]) -> None:
    """A second, different batch must not be discarded while the first is queued."""
    client, engine, _cfg, store, heads = env
    _create(env)
    url = "https://podcast-files.example.org/audio/2015/first.mp3"
    heads[url] = (200, GOOD_HEADERS)
    token = _wizard_token(client)
    first = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data=_commit_rows([_happy_row()], token),
        follow_redirects=False,
    )
    assert first.status_code == 303
    second = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data=_commit_rows([_happy_row(title="A different batch")], token),
        follow_redirects=False,
    )
    assert second.status_code == 303
    jobs = [j for j in JobQueue(engine).list() if j.kind == IMPORT_LEGACY]
    assert len(jobs) == 2
    # An identical resubmission of the latest batch is still deduplicated.
    third = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data=_commit_rows([_happy_row(title="A different batch")], token),
        follow_redirects=False,
    )
    assert third.status_code == 303
    jobs = [j for j in JobQueue(engine).list() if j.kind == IMPORT_LEGACY]
    assert len(jobs) == 2
    assert store.objects == {}


def test_failed_commit_errors_attach_to_correct_rows(env: tuple[Any, ...]) -> None:
    """After a failed commit, per-row errors must appear on the rows they belong to,
    and already-imported sermons must not be duplicated into the form."""
    client, engine, cfg, store, heads = env
    _create(env)
    url = "https://podcast-files.example.org/audio/2015/first.mp3"
    heads[url] = (200, GOOD_HEADERS)
    token = _wizard_token(client)
    resp = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data=_commit_rows([_happy_row()], token),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    _run_import_job(engine, cfg)

    # Now the form shows one imported row (index 0, unchecked). A new row at
    # index 1 failing verification must carry its error at index 1.
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text("DELETE FROM jobs"))
    bad = "https://podcast-files.example.org/gone.mp3"
    heads[bad] = (404, {})
    token = _wizard_token(client)
    rows = [
        _happy_row(include=""),  # the already-imported row, unchecked
        _happy_row(legacy_id="new-row", url=bad, title="New Row"),
    ]
    resp = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data=_commit_rows(rows, token),
    )
    assert resp.status_code == 400
    # Exactly two rows rendered — the imported sermon is not duplicated.
    assert resp.text.count('name="row_legacy_id"') == 2
    # The 404 error appears inside the second row's markup: after its hidden
    # legacy-id input and before the end of the page, never inside the first row.
    # The first row's fieldset carries no error; the second row's does.
    first_fieldset = resp.text.split("</fieldset>", 1)[0]
    assert "404" not in first_fieldset
    remainder = resp.text.split("</fieldset>", 1)[1]
    second_fieldset = remainder.split("</fieldset>", 1)[0]
    assert "404" in second_fieldset
    assert 'value="new-row"' in second_fieldset
    assert store.objects != {}


def test_csv_blank_url_rows_are_kept_for_editing(env: tuple[Any, ...]) -> None:
    client = env[0]
    _create(env)
    token = _wizard_token(client)
    csv_text = (
        "url,date,title\n"
        "https://old.example.org/a.mp3,2015-03-01,Has Url\n"
        ",2015-03-08,Missing Url\n"
    )
    resp = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data={"csrf_token": token, "action": "preview_csv", "csv_text": csv_text},
    )
    assert resp.status_code == 200
    assert 'value="Has Url"' in resp.text
    assert 'value="Missing Url"' in resp.text


def test_blank_url_csv_rows_rekeyed_by_url_at_commit(env: tuple[Any, ...]) -> None:
    """Two blank-URL rows that turn out to be different recordings must not collide."""
    client, engine, _cfg, store, heads = env
    _create(env)
    url_a = "https://old.example.org/recording-a.mp3"
    heads[url_a] = (200, GOOD_HEADERS)
    token = _wizard_token(client)
    # Simulate what the preview produces for a blank-URL row: a csv-row placeholder id.
    page = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data={
            "csrf_token": token,
            "action": "preview_csv",
            "csv_text": "url,date,title\n,2015-03-08,Missing Url\n",
        },
    )
    assert page.status_code == 200
    match = re.search(r'name="row_legacy_id" value="([^"]+)"', page.text)
    assert match is not None
    placeholder = match.group(1)
    assert placeholder.startswith("pending-")
    # Commit with a URL filled in: the placeholder must be rekeyed from the URL.
    rows = [
        _happy_row(legacy_id=placeholder, key="", url=url_a, date="2015-03-08", title="Missing Url")
    ]
    resp = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data=_commit_rows(rows, token),
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text[:1500]
    jobs = [j for j in JobQueue(engine).list() if j.kind == IMPORT_LEGACY]
    assert len(jobs) == 1
    final_id = jobs[0].payload["items"][0]["legacy_id"]
    assert not final_id.startswith("pending-")
    assert store.objects == {}


def test_restore_batch_after_distinct_edit_is_not_deduped(env: tuple[Any, ...]) -> None:
    """With batches A then B queued, resubmitting A is a restore, not a duplicate."""
    client, engine, _cfg, _store, heads = env
    _create(env)
    url = "https://podcast-files.example.org/audio/2015/first.mp3"
    heads[url] = (200, GOOD_HEADERS)
    token = _wizard_token(client)
    for title in ("Original Title", "Edited Title", "Original Title"):
        resp = client.post(
            "/admin/inputs-outputs/outputs/archive/import-legacy",
            data=_commit_rows([_happy_row(title=title)], token),
            follow_redirects=False,
        )
        assert resp.status_code == 303
    jobs = [j for j in JobQueue(engine).list() if j.kind == IMPORT_LEGACY]
    # All three enqueue: the third batch restores the original after the edit.
    assert len(jobs) == 3
    assert jobs[-1].payload["items"][0]["title"] == "Original Title"
    # But resubmitting the latest batch verbatim is still deduplicated.
    resp = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data=_commit_rows([_happy_row(title="Original Title")], token),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    jobs = [j for j in JobQueue(engine).list() if j.kind == IMPORT_LEGACY]
    assert len(jobs) == 3


def test_csv_row_filename_id_stable_on_metadata_reimport(env: tuple[Any, ...]) -> None:
    """A csv import id that happens to start like the old placeholder prefix must
    not be rekeyed on re-import: editing metadata of an imported sermon whose file
    was named e.g. row-sermon.mp3 updates in place instead of duplicating."""
    client, engine, cfg, store, heads = env
    _create(env)
    url = "https://old.example.org/row-sermon.mp3"
    heads[url] = (200, GOOD_HEADERS)
    token = _wizard_token(client)
    from georg.web.import_legacy import _csv_legacy_id

    stable_id = _csv_legacy_id(url)
    assert stable_id.startswith("csv-")
    rows = [_happy_row(legacy_id=stable_id, key="", url=url, title="Original")]
    resp = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data=_commit_rows(rows, token),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    jobs = [j for j in JobQueue(engine).list() if j.kind == IMPORT_LEGACY]
    assert jobs[0].payload["items"][0]["legacy_id"] == stable_id
    _run_import_job(engine, cfg)

    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text("DELETE FROM jobs"))
    # Re-import with edited metadata: the id must survive unchanged.
    resp = client.post(
        "/admin/inputs-outputs/outputs/archive/import-legacy",
        data=_commit_rows(
            [_happy_row(legacy_id=stable_id, key="", url=url, title="Edited")], token
        ),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    jobs = [j for j in JobQueue(engine).list() if j.kind == IMPORT_LEGACY]
    assert len(jobs) == 1
    assert jobs[0].payload["items"][0]["legacy_id"] == stable_id
    _run_import_job(engine, cfg)
    state_keys = [k for k in store.objects if k.startswith("_meta/publications/")]
    assert len(state_keys) == 1
