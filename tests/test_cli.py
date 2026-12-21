# SPDX-License-Identifier: AGPL-3.0-only
import argparse
import io
import shutil
import subprocess
from datetime import date
from pathlib import Path

import pytest

from georg import __version__
from georg.cli import main, parse_timestamp
from georg.media import probe


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_no_args_succeeds() -> None:
    assert main([]) == 0


@pytest.mark.parametrize(
    ("text", "ms"),
    [("90", 90_000), ("1:30.5", 90_500), ("01:02:03.250", 3_723_250), ("0:00:00", 0)],
)
def test_parse_timestamp(text: str, ms: int) -> None:
    assert parse_timestamp(text) == ms


def test_parse_timestamp_rejects_garbage() -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        parse_timestamp("1:2:3:4")


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_master_sample_writes_ab_pair(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    src = tmp_path / "service.mp4"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "anoisesrc=color=pink:amplitude=0.05:duration=8",
         "-f", "lavfi", "-i", "color=size=64x64:rate=10:duration=8",
         "-shortest", "-c:v", "libx264", "-c:a", "aac", str(src)],
        check=True,
    )  # fmt: skip
    out = tmp_path / "ab"
    assert main(["master-sample", str(src), str(out), "--start", "0:01", "--end", "0:06"]) == 0
    printed = capsys.readouterr().out.split()
    assert printed == [str(out / "A_unprocessed.mp3"), str(out / "B_mastered.mp3")]
    for name in printed:
        info = probe(Path(name))
        assert abs(info.duration_ms - 5000) <= 250 and info.channels == 2
    assert sorted(p.name for p in out.iterdir()) == ["A_unprocessed.mp3", "B_mastered.mp3"]


def _config_file(tmp_path: Path, discovery: str = "") -> Path:
    path = tmp_path / "georg.toml"
    root = tmp_path / "drive"
    root.mkdir(exist_ok=True)
    processors = "\n".join(
        f'[processors.{k}]\ntype = "unused"'
        for k in ("classifier", "detector", "transcriber", "formatter", "metadata")
    )
    section = f"\n[discovery]\n{discovery}\n" if discovery else ""
    path.write_text(
        f'instance = "test"\ndata_dir = "{tmp_path / "data"}"\n{section}\n'
        f'[[inputs]]\nname = "drive"\ntype = "local_folder"\n'
        f'[inputs.options]\nroot = "{root}"\n\n{processors}\n'
    )
    return path


def _processor_config(tmp_path: Path, detector: str) -> Path:
    path = tmp_path / f"georg-{detector}.toml"
    path.write_text(
        f'instance = "test"\ndata_dir = "{tmp_path / "data"}"\n'
        '[[inputs]]\nname = "drive"\ntype = "local_folder"\n[processors]\n'
        'classifier = { type = "ina_speech_segmenter" }\n'
        f'detector = {{ type = "{detector}" }}\n'
        'transcriber = { type = "faster_whisper" }\nmetadata = { type = "rules" }\n'
    )
    return path


def test_check_config_accepts_llm_detector(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _processor_config(tmp_path, "llm")
    assert main(["check-config", "--config", str(config)]) == 0
    assert "configuration valid" in capsys.readouterr().out


def test_check_config_rejects_heuristic_detector(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _processor_config(tmp_path, "heuristic")
    assert main(["check-config", "--config", str(config)]) == 1
    assert 'use type = "llm"' in capsys.readouterr().err


def test_discover_since_overrides_config_start_date(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import os
    import time

    from georg.db import create_engine
    from georg.db.engine import database_path, session_factory
    from georg.db.repositories import ServiceRepository

    root = tmp_path / "drive"
    for name in ("SPX 10.25.26", "SPX 11.01.26"):
        folder = root / name
        folder.mkdir(parents=True)
        media = folder / "a.mp4"
        media.write_bytes(b"x")
        old = time.time() - 3600
        os.utime(media, (old, old))
    config = _config_file(tmp_path, discovery="start_date = 2026-11-01")

    assert main(["discover", "--config", str(config)]) == 0
    assert "1 new service(s)" in capsys.readouterr().out

    assert main(["discover", "--config", str(config), "--since", "2026-10-01"]) == 0
    assert "1 new service(s)" in capsys.readouterr().out

    engine = create_engine(database_path(tmp_path / "data"))
    with session_factory(engine)() as s:
        dates = sorted(svc.service_date for svc in ServiceRepository(s).newest_first())
    engine.dispose()
    assert dates == [date(2026, 10, 25), date(2026, 11, 1)]


def test_discover_and_cleanup_use_saved_settings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import os
    import time

    from georg.db import create_engine, upgrade
    from georg.db.engine import database_path, session_factory
    from georg.db.repositories import SettingsRepository, UserRepository

    root = tmp_path / "drive"
    folder = root / "SPX 11.01.26"
    folder.mkdir(parents=True)
    media = folder / "a.mp4"
    media.write_bytes(b"x")
    old = time.time() - 3600
    os.utime(media, (old, old))
    config = _config_file(tmp_path, discovery="start_date = 2026-10-01")
    config.write_text(config.read_text() + "\n[retention]\ndays = 0\n")

    db_path = database_path(tmp_path / "data")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    upgrade(db_path)
    engine = create_engine(db_path)
    with session_factory(engine)() as s:
        user = UserRepository(s).add("root", "hash", "admin")
        SettingsRepository(s).set("discovery.start_date", "2026-11-15", user.id)
        SettingsRepository(s).set("retention.days", 60, user.id)
        s.commit()

    assert main(["discover", "--config", str(config)]) == 0
    assert "0 new service(s) queued" in capsys.readouterr().out
    assert main(["cleanup", "--dry-run", "--config", str(config)]) == 0
    assert "0 service(s), 0 bytes would be freed (dry run)" in capsys.readouterr().out
    engine.dispose()


def test_user_add_stores_an_argon2_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from georg.db import create_engine
    from georg.db.engine import database_path, session_factory
    from georg.db.repositories import UserRepository
    from georg.web.auth import verify_password

    config = _config_file(tmp_path)
    argv = ["user", "add", "alice", "--role", "reviewer"]
    monkeypatch.setenv("GEORG_CONFIG", str(config))
    monkeypatch.setattr("sys.stdin", io.StringIO("long enough password\n"))
    assert main([*argv, "--password-stdin"]) == 0
    assert "added reviewer 'alice'" in capsys.readouterr().out

    engine = create_engine(database_path(tmp_path / "data"))
    with session_factory(engine)() as s:
        user = UserRepository(s).by_username("alice")
        assert user is not None
        assert user.role == "reviewer"
        assert user.password_hash.startswith("$argon2id$")
        assert verify_password(user.password_hash, "long enough password")
    engine.dispose()

    monkeypatch.setattr("sys.stdin", io.StringIO("long enough password\n"))
    assert main([*argv, "--password-stdin"]) == 1
    assert "already exists" in capsys.readouterr().err


def test_user_add_rejects_short_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config_file(tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
    argv = ["user", "add", "bob", "--role", "admin", "--config", str(config), "--password-stdin"]
    assert main(argv) == 1
    assert "at least 8 characters" in capsys.readouterr().err


def test_web_refuses_to_start_without_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GEORG_SECRET_KEY", raising=False)
    assert main(["web", "--config", str(_config_file(tmp_path))]) == 1
    assert "GEORG_SECRET_KEY" in capsys.readouterr().err


def test_web_dev_runs_without_secret(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn

    monkeypatch.delenv("GEORG_SECRET_KEY", raising=False)
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.append(kw))
    config = str(_config_file(tmp_path))
    assert main(["web", "--config", config, "--dev", "--port", "8123"]) == 0
    assert calls == [{"host": "127.0.0.1", "port": 8123, "proxy_headers": True}]


def test_drive_login_rejects_a_non_desktop_client(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client = tmp_path / "client.json"
    client.write_text('{"web": {"client_id": "a", "client_secret": "b"}}')
    out = tmp_path / "creds.json"
    assert main(["drive-login", "--client", str(client), "--out", str(out)]) == 1
    assert "Desktop app" in capsys.readouterr().err
    assert not out.exists()


def test_reprocess_enqueues_a_process_job(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from georg.core.types import SourceItem, SourcePart
    from georg.db import create_engine, upgrade
    from georg.db.engine import database_path, session_factory
    from georg.db.repositories import ServiceRepository
    from georg.jobs.queue import JobQueue

    config = _config_file(tmp_path)
    db_path = database_path(tmp_path / "data")
    upgrade(db_path)
    engine = create_engine(db_path)
    with session_factory(engine).begin() as s:
        service, _ = ServiceRepository(s).add_discovered(
            SourceItem(
                source_type="local_folder",
                source_ref="SPX 11.01.26",
                parts=(SourcePart(ref="1.wav", name="1.wav", size=1, checksum="x"),),
            )
        )
        service_id = service.id

    assert main(["reprocess", str(service_id), "--config", str(config)]) == 0
    assert f"queued reprocess job 1 for service {service_id}" in capsys.readouterr().out
    [job] = JobQueue(engine).list()
    assert job.kind == "process"
    assert job.payload == {"service_id": service_id, "reprocess": True}

    assert main(["reprocess", "999", "--config", str(config)]) == 1
    assert "not found" in capsys.readouterr().err
    engine.dispose()


def test_reprocess_can_exclude_a_recording_part(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from georg.core.types import SourceItem, SourcePart
    from georg.db import create_engine, upgrade
    from georg.db.engine import database_path, session_factory
    from georg.db.repositories import ServiceRepository
    from georg.jobs.queue import JobQueue

    config = _config_file(tmp_path)
    db_path = database_path(tmp_path / "data")
    upgrade(db_path)
    engine = create_engine(db_path)
    with session_factory(engine).begin() as s:
        service, _ = ServiceRepository(s).add_discovered(
            SourceItem(
                source_type="local_folder",
                source_ref="SPX 11.01.26",
                parts=(
                    SourcePart(ref="1.wav", name="1.wav", size=1, checksum="x"),
                    SourcePart(ref="2.wav", name="2.wav", size=2, checksum="y"),
                ),
            )
        )
        service_id = service.id

    assert main(["reprocess", str(service_id), "--exclude-part", "2", "--config", str(config)]) == 0
    assert "queued reprocess job" in capsys.readouterr().out
    with session_factory(engine)() as s:
        parts = ServiceRepository(s).get(service_id).parts
        assert [part.included for part in parts] == [True, False]
    assert len(JobQueue(engine).list()) == 1

    assert (
        main(
            [
                "reprocess",
                str(service_id),
                "--exclude-part",
                "1.wav",
                "--exclude-part",
                "2.wav",
                "--config",
                str(config),
            ]
        )
        == 1
    )
    assert "at least one recording part" in capsys.readouterr().out
    assert len(JobQueue(engine).list()) == 1
    engine.dispose()


def test_cleanup_dry_run_with_days_while_off(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config_file(tmp_path)
    config.write_text(config.read_text() + "\n[retention]\ndays = 0\n")
    assert main(["cleanup", "--dry-run", "--config", str(config)]) == 0
    assert "pass --days N" in capsys.readouterr().out
    assert main(["cleanup", "--dry-run", "--days", "60", "--config", str(config)]) == 0
    assert "0 service(s), 0 bytes would be freed (dry run)" in capsys.readouterr().out


def test_local_admin_link(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """`georg auth local-admin-link` prints a one-time URL that logs the admin in."""

    from fastapi.testclient import TestClient

    from georg.core.config import load_config
    from georg.db import create_engine
    from georg.db.engine import database_path, session_factory
    from georg.db.repositories import UserRepository
    from georg.web import create_app
    from georg.web.auth import hash_password

    config_path = _config_file(tmp_path)
    config_path.write_text(
        config_path.read_text() + '\n[review]\nbase_url = "https://georg.example.org"\n'
    )
    from georg.db import upgrade

    config = load_config(config_path)
    path = database_path(config.data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    upgrade(path)
    engine = create_engine(path)
    with session_factory(engine).begin() as session:
        UserRepository(session).add("boss", hash_password("correct horse"), "admin")
    argv = ["auth", "local-admin-link", "boss", "--config", str(config_path)]
    assert main(argv) == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith("https://georg.example.org/login/local/")
    token = out.rsplit("/", 1)[-1]

    app = create_app(config, engine, secret_key="test-secret")
    with TestClient(app) as client:
        response = client.get(f"/login/local/{token}", follow_redirects=False)
        assert response.status_code == 303
        assert client.get("/", follow_redirects=False).status_code == 200

    # one-time use
    app2 = create_app(config, engine, secret_key="test-secret")
    with TestClient(app2) as client2:
        assert client2.get(f"/login/local/{token}", follow_redirects=False).status_code == 403
    engine.dispose()


def test_local_admin_link_rejects_non_admin(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from georg.core.config import load_config
    from georg.db import create_engine
    from georg.db.engine import database_path, session_factory
    from georg.db.repositories import UserRepository
    from georg.web.auth import hash_password

    config_path = _config_file(tmp_path)
    from georg.db import upgrade

    config = load_config(config_path)
    path = database_path(config.data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    upgrade(path)
    engine = create_engine(path)
    with session_factory(engine).begin() as session:
        UserRepository(session).add("viewer", hash_password("correct horse"), "viewer")
    engine.dispose()
    assert main(["auth", "local-admin-link", "viewer", "--config", str(config_path)]) == 1
    assert "not an admin" in capsys.readouterr().err


def test_import_legacy_cli_delegates_and_writes_redirects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import georg.cli as cli
    import georg.pipeline.service as service

    jsonl = tmp_path / "legacy.jsonl"
    jsonl.write_text('{"date":"2010-01-03","title":"Old sermon"}\n')
    redirects = tmp_path / "redirects.csv"
    monkeypatch.setattr(cli, "_open", lambda args: (object(), object()))
    monkeypatch.setattr(cli, "_with_saved_settings", lambda config, engine: config)
    import georg.db.engine as db_engine

    monkeypatch.setattr(db_engine, "session_factory", lambda engine: object())
    seen: dict[str, object] = {}

    def fake_import(*args: object, **kwargs: object) -> service.LegacyJsonlImportResult:
        seen["args"] = args
        seen["kwargs"] = kwargs
        return service.LegacyJsonlImportResult(
            output_name="archive",
            imported=1,
            refs=(),
            archive_base="https://sermons.example.org",
            target_urls={"legacy-1": "https://sermons.example.org/sermons/2010/x/"},
            source_paths={"legacy-1": ("/sermons/old-sermon/",)},
        )

    monkeypatch.setattr(service, "import_legacy_jsonl", fake_import)
    assert (
        cli.main(
            [
                "import-legacy",
                "--output",
                "archive",
                "--file",
                str(jsonl),
                "--config",
                str(tmp_path / "georg.toml"),
                "--verify-audio",
                "--dry-run",
                "--redirects-out",
                str(redirects),
                "--legacy-index-path",
                "/sermons/",
                "--legacy-feed-path",
                "/feed.php",
            ]
        )
        == 0
    )
    assert seen["kwargs"] == {"verify_audio": True, "dry_run": True}
    assert "validated 1 legacy sermon(s)" in capsys.readouterr().out
    assert redirects.read_text() == (
        "source_path,target_url\n"
        "/feed.php,https://sermons.example.org/feed.xml\n"
        "/sermons/,https://sermons.example.org/\n"
        "/sermons/old-sermon/,https://sermons.example.org/sermons/2010/x/\n"
    )


def test_import_legacy_cli_missing_file_fails_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import georg.cli as cli

    monkeypatch.setattr(cli, "_open", lambda args: (object(), object()))
    monkeypatch.setattr(cli, "_with_saved_settings", lambda config, engine: config)
    assert (
        cli.main(
            [
                "import-legacy",
                "--output",
                "archive",
                "--file",
                str(tmp_path / "missing.jsonl"),
                "--config",
                str(tmp_path / "georg.toml"),
            ]
        )
        == 1
    )
    assert "cannot read" in capsys.readouterr().err
