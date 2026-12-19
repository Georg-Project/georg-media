# SPDX-License-Identifier: AGPL-3.0-only
import os
import re
import stat
import subprocess
from pathlib import Path
from typing import Any

import yaml

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
SECRET_NAMES = re.compile(r"(SECRET|PASSWORD|_KEY|TOKEN)", re.IGNORECASE)


def _compose() -> dict[str, Any]:
    loaded = yaml.safe_load((DEPLOY / "compose.yaml").read_text())
    assert isinstance(loaded, dict)
    return loaded


def test_services() -> None:
    services = _compose()["services"]
    assert {"georg-web", "georg-worker", "caddy", "litestream"} <= set(services)
    assert services["caddy"]["ports"][:2] == ["80:80", "443:443"]
    assert "${GEORG_ROOT:-/srv/georg}/caddy/data:/data" in services["caddy"]["volumes"]


def test_image_is_configurable_and_defaults_to_local_build() -> None:
    assert _compose()["x-georg"]["image"] == "${GEORG_IMAGE:-georg:local}"


def test_secrets_only_from_env_file() -> None:
    compose = _compose()
    for name, service in compose["services"].items():
        for key in service.get("environment", {}):
            assert not SECRET_NAMES.search(key), f"{name}: {key} must come from the env file"
    for name in ("georg-web", "georg-worker"):
        assert compose["services"][name]["env_file"] == ["${GEORG_RUN:-/run/georg}/georg.env"]


def test_worker_can_request_poweroff() -> None:
    worker = _compose()["services"]["georg-worker"]
    assert "${GEORG_RUN:-/run/georg}/shutdown:/run/georg/shutdown" in worker["volumes"]
    unit = (DEPLOY / "aws/systemd/georg-poweroff.path").read_text()
    assert "PathExists=/run/georg/shutdown/poweroff" in unit


def test_litestream_replicates_the_database() -> None:
    config = yaml.safe_load((DEPLOY / "litestream.yml").read_text())
    (db,) = config["dbs"]
    assert db["path"] == "/var/lib/georg/georg.sqlite3"
    assert db["replicas"][0]["type"] == "s3"
    assert db["replicas"][0]["bucket"] == "${GEORG_BACKUP_BUCKET}"


def test_caddy_serves_only_the_origin_hostname() -> None:
    caddyfile = (DEPLOY / "Caddyfile").read_text()
    assert "{$GEORG_ORIGIN_HOSTNAME:georg.stpaulaustin.org}" in caddyfile
    assert "GEORG_HOSTNAME" not in caddyfile
    env = _compose()["services"]["caddy"]["environment"]
    assert "GEORG_ORIGIN_HOSTNAME" in env


def test_aws_config_example_loads_and_watchdog_reaches_the_host() -> None:
    from georg.core.config import load_config

    config = load_config(DEPLOY / "georg.aws.toml")
    assert config.idle_shutdown_minutes is not None
    assert config.idle_shutdown_command == ("touch", "/run/georg/shutdown/poweroff")
    data_mount = "${GEORG_ROOT:-/srv/georg}/data:" + str(config.data_dir)
    assert data_mount in _compose()["services"]["georg-worker"]["volumes"]


def test_aws_config_sftp_output_options_validate() -> None:
    from georg.core.config import load_config
    from georg.modules.outputs.sftp import SftpOptions

    config = load_config(DEPLOY / "georg.aws.toml")
    (phone,) = [o for o in config.outputs if o.type == "sftp"]
    options = SftpOptions.model_validate(dict(phone.options))
    assert str(options.key_path) == "/run/secrets/sftp-key"
    assert str(options.known_hosts) == "/run/secrets/sftp-known-hosts"


def test_dockerfile_disables_uv_cache() -> None:
    dockerfile = (DEPLOY / "Dockerfile").read_text()
    assert "UV_NO_CACHE=1" in dockerfile


def test_upgrade_prunes_older_tagged_georg_images_but_keeps_running(tmp_path: Path) -> None:
    upgrade_script = DEPLOY / "upgrade.sh"
    subprocess.run(["sh", "-n", str(upgrade_script)], check=True)

    log_file = tmp_path / "docker.log"
    fake_docker = tmp_path / "docker"
    fake_docker.write_text(
        f"""#!/bin/sh
echo "$*" >> "{log_file}"
case "$1" in
  compose)
    shift
    while [ "$1" = "--env-file" ]; do shift 2; done
    case "$1" in
      ps)
        if [ "$3" = "georg-web" ]; then echo "cid-web"; fi
        if [ "$3" = "georg-worker" ]; then echo "cid-worker"; fi
        ;;
      run|up) exit 0 ;;
    esac
    ;;
  inspect)
    case "$*" in
      *RepoDigests*) echo "ghcr.io/georg-project/georg-media@sha256:running" ;;
      *Health.Status*) echo "healthy" ;;
      *cid-web*|*cid-worker*) echo "sha256:id-running" ;;
    esac
    ;;
  images)
    case "$*" in
      *ghcr.io/georg-project/georg-media*)
        echo "sha256:id-running ghcr.io/georg-project/georg-media:0.1.10"
        echo "sha256:id-old-new ghcr.io/georg-project/georg-media:0.1.8"
        echo "sha256:id-stale-major ghcr.io/georg-project/georg-media:0"
        echo "sha256:id-dangling ghcr.io/georg-project/georg-media:<none>"
        ;;
      *ghcr.io/xanc/georg*)
        echo "sha256:id-legacy ghcr.io/xanc/georg:0.1.9"
        ;;
    esac
    ;;
  rmi|image|pull) exit 0 ;;
esac
"""
    )
    fake_docker.chmod(fake_docker.stat().st_mode | stat.S_IXUSR)

    env = dict(os.environ)
    env["PATH"] = f"{tmp_path}:{env['PATH']}"
    env["GEORG_ENV_FILE"] = str(tmp_path / "host.env")
    (tmp_path / "host.env").write_text("")

    result = subprocess.run(
        ["sh", str(upgrade_script), "0"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Georg is healthy on ghcr.io/georg-project/georg-media:0" in result.stdout

    calls = log_file.read_text().splitlines()
    assert "rmi ghcr.io/georg-project/georg-media:0.1.8" in calls
    assert "rmi ghcr.io/georg-project/georg-media:0" in calls
    assert "rmi ghcr.io/xanc/georg:0.1.9" in calls
    assert not any("0.1.10" in c and c.startswith("rmi ") for c in calls)
    assert not any("<none>" in c and c.startswith("rmi ") for c in calls)
    assert "image prune -f" in calls
    assert calls.index("rmi ghcr.io/georg-project/georg-media:0") < calls.index(
        "pull ghcr.io/georg-project/georg-media:0"
    )
    assert calls.index("rmi ghcr.io/xanc/georg:0.1.9") < calls.index(
        "pull ghcr.io/georg-project/georg-media:0"
    )
