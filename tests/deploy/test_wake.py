# SPDX-License-Identifier: AGPL-3.0-only
from typing import Any

import pytest
from deploy_scripts import load

wake = load("wake/index.py", "georg_wake")


class FakeEc2:
    def __init__(self, state: str) -> None:
        self.state = state
        self.started: list[list[str]] = []

    def describe_instances(self, InstanceIds: list[str]) -> dict[str, Any]:
        assert InstanceIds == ["i-0123"]
        return {"Reservations": [{"Instances": [{"State": {"Name": self.state}}]}]}

    def start_instances(self, InstanceIds: list[str]) -> dict[str, Any]:
        self.started.append(InstanceIds)
        return {}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INSTANCE_ID", "i-0123")
    monkeypatch.setenv("ORIGIN_URL", "https://origin.georg.example.org/")


def _call(ec2: FakeEc2, *, healthy: bool = False, **event: str) -> dict[str, Any]:
    probes: list[str] = []

    def probe(url: str) -> bool:
        probes.append(url)
        return healthy

    result: dict[str, Any] = wake.handler(event, None, ec2=ec2, probe=probe)
    if probes:
        assert probes == ["https://origin.georg.example.org"]
    return result


def test_stopped_instance_is_started() -> None:
    ec2 = FakeEc2("stopped")
    result = _call(ec2, rawPath="/sermons/5")
    assert ec2.started == [["i-0123"]]
    assert result["statusCode"] == 200
    assert "about a minute" in result["body"]
    assert 'http-equiv="refresh"' in result["body"]
    assert result["headers"]["Cache-Control"] == "no-store"


def test_pending_instance_shows_page_without_starting_again() -> None:
    ec2 = FakeEc2("pending")
    result = _call(ec2)
    assert result["statusCode"] == 200
    assert "about a minute" in result["body"]
    assert ec2.started == []


def test_running_but_unhealthy_instance_keeps_starting() -> None:
    ec2 = FakeEc2("running")
    result = _call(ec2, healthy=False)
    assert result["statusCode"] == 200
    assert "about a minute" in result["body"]
    assert ec2.started == []


def test_healthy_instance_reloads_same_url_instead_of_redirecting() -> None:
    result = _call(FakeEc2("running"), healthy=True, rawPath="/sermons/5")
    assert result["statusCode"] == 200
    assert "Location" not in result["headers"]
    assert 'http-equiv="refresh"' in result["body"]
    assert "Georg Media is up" in result["body"]


def test_stopping_instance_waits() -> None:
    ec2 = FakeEc2("stopping")
    result = _call(ec2)
    assert "shutting down" in result["body"]
    assert ec2.started == []


def test_terminated_instance_is_an_error() -> None:
    result = _call(FakeEc2("terminated"))
    assert result["statusCode"] == 503


def test_healthy_probe_handles_connection_errors() -> None:
    assert wake.healthy("http://127.0.0.1:9", timeout=0.5) is False


def _s3_event() -> dict[str, Any]:
    return {
        "Records": [
            {
                "eventSource": "aws:s3",
                "s3": {
                    "bucket": {"name": "georg-ingest-test"},
                    "object": {"key": "incoming/SPX 12.20.26/_complete"},
                },
            }
        ]
    }


def test_s3_event_starts_stopped_instance_without_probing() -> None:
    ec2 = FakeEc2("stopped")
    result = _call(ec2, **_s3_event())
    assert ec2.started == [["i-0123"]]
    assert result["headers"]["Content-Type"] == "application/json"
    assert '"started": true' in result["body"]


def test_s3_event_on_running_instance_does_not_probe() -> None:
    ec2 = FakeEc2("running")
    result = _call(ec2, healthy=False, **_s3_event())
    assert ec2.started == []
    assert "already running" in result["body"]


def test_s3_event_on_pending_instance_reports_starting() -> None:
    result = _call(FakeEc2("pending"), **_s3_event())
    assert "starting" in result["body"]


def test_s3_event_on_stopping_instance_raises_for_async_retry() -> None:
    with pytest.raises(RuntimeError, match="stopping"):
        _call(FakeEc2("stopping"), **_s3_event())


def test_s3_event_on_shutting_down_instance_raises_for_async_retry() -> None:
    with pytest.raises(RuntimeError, match="shutting-down"):
        _call(FakeEc2("shutting-down"), **_s3_event())
