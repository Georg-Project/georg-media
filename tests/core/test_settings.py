# SPDX-License-Identifier: AGPL-3.0-only
from pathlib import Path

import pytest

from georg.core.config import GeorgConfig
from georg.core.errors import ConfigError
from georg.core.settings import apply_overrides, value_at


def config(tmp_path: Path) -> GeorgConfig:
    return GeorgConfig.model_validate({
        "instance": "test",
        "data_dir": tmp_path,
        "inputs": [{"name": "drive", "type": "google_drive", "options": {}}],
        "processors": {k: {"type": "unused"} for k in
                       ("classifier", "detector", "transcriber", "formatter", "metadata")},
        "outputs": [{"name": "site", "type": "wordpress", "options": {}}],
    })  # fmt: skip


def test_apply_overrides_to_plain_and_named_settings(tmp_path: Path) -> None:
    effective = apply_overrides(
        config(tmp_path),
        {
            "idle_shutdown_minutes": 15,
            "retention.days": 30,
            "review.notify": ["reviewer@example.org"],
            "inputs.drive.options.stable_minutes": 2.5,
            "outputs.site.options.status": "publish",
            "renditions.sermon.channels": 2,
        },
    )
    assert effective.idle_shutdown_minutes == 15
    assert effective.retention.days == 30
    assert effective.review.notify == ("reviewer@example.org",)
    assert effective.inputs[0].options["stable_minutes"] == 2.5
    assert effective.outputs[0].options["status"] == "publish"
    assert effective.renditions[0].channels == 2
    assert value_at(effective, "outputs.site.options.status") == "publish"


def test_invalid_override_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="retention"):
        apply_overrides(config(tmp_path), {"retention.days": -1})
    with pytest.raises(ConfigError, match="unknown setting"):
        apply_overrides(config(tmp_path), {"review.nope": True})
    assert apply_overrides(config(tmp_path), {"renditions.sermon.sample_rate": 0})
    with pytest.raises(ConfigError, match="sample_rate"):
        apply_overrides(config(tmp_path), {"renditions.sermon.sample_rate": 12345})


def test_overrides_for_removed_modules_are_ignored(tmp_path: Path) -> None:
    effective = apply_overrides(
        config(tmp_path),
        {
            "outputs.missing.options.status": "publish",
            "inputs.missing.options.stable_minutes": 2.5,
            "renditions.missing.channels": 2,
            "processors.sermon_transcriber.options.beam_size": 1,
        },
    )
    assert effective.outputs[0].options == {}
