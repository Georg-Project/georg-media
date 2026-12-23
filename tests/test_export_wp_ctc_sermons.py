# SPDX-License-Identifier: AGPL-3.0-only
"""Offline tests for contrib/export_wp_ctc_sermons.php: the exporter runs against a
stubbed wp-load.php fixture (no network, no real WordPress)."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
EXPORTER = REPO / "contrib" / "export_wp_ctc_sermons.php"

php = shutil.which("php")
pytestmark = pytest.mark.skipif(php is None, reason="php CLI not installed")

STUB_WP_LOAD = """<?php
// Minimal WordPress stub for offline exporter tests.
function wp_get_post_terms($post_id, $taxonomy, $args = []) { return []; }
function is_wp_error($thing) { return false; }
function get_post_meta($post_id, $key, $single = false) {
    if ($key === 'enclosure' && $single === false) { return []; }
    return '';
}
function wp_parse_url($url, $component = -1) { return parse_url($url, $component); }
function get_permalink($post_id) { return 'https://example.org/sermons/sample/'; }
function get_the_title($post_id) { return 'Sample Sermon'; }
function get_posts($args) {
    $post = new stdClass();
    $post->ID = 42;
    $post->post_date_gmt = '0000-00-00 00:00:00';
    $post->post_date = '2024-03-17 10:30:00';
    $post->post_password = '';
    $post->post_content = '<p>Body</p>';
    $post->post_name = 'sample';
    $post->guid = 'https://example.org/?p=42';
    return [$post];
}
"""


def run_php(args: list[str], *, stdin_file: Path | None = None) -> subprocess.CompletedProcess[str]:
    if stdin_file is None:
        return subprocess.run(
            [str(php), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    with open(stdin_file, "rb") as stdin:
        return subprocess.run(
            [str(php), *args],
            stdin=stdin,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )


def test_no_fatal_when_run_via_stdin_pipe() -> None:
    """`php -- < export_wp_ctc_sermons.php` must not hit a Fatal error for the missing
    STDERR constant: usage text prints and the exit code is a clean nonzero."""
    result = run_php([], stdin_file=EXPORTER)
    assert "Fatal error" not in result.stderr
    assert "STDERR" not in result.stderr
    assert "wp-load" in result.stderr
    assert result.returncode == 1


def test_zero_post_date_gmt_falls_back_to_post_date(tmp_path: Path) -> None:
    """A WordPress `0000-00-00 00:00:00` post_date_gmt falls back to post_date so the
    exported date/published_at stay valid instead of producing -0001-11-30."""
    wp_load = tmp_path / "wp-load.php"
    wp_load.write_text(STUB_WP_LOAD)
    out = tmp_path / "out.jsonl"
    result = run_php(
        [str(EXPORTER), f"--wp-load={wp_load}", f"--out={out}"],
    )
    assert result.returncode == 0, result.stderr
    rows = [json.loads(line) for line in out.read_text().splitlines() if line.strip()]
    assert len(rows) == 1
    row = rows[0]
    assert row["date"] == "2024-03-17"
    assert row["published_at"].startswith("2024-03-17T")
    assert "-0001" not in row["date"]
    assert "-0001" not in row["published_at"]


STUB_WP_LOAD_TZ = STUB_WP_LOAD.replace(
    "function get_posts($args) {",
    """function get_gmt_from_date($local) {
    // Simulates a UTC+6 site: local 23:30 becomes 05:30 GMT the next day.
    return gmdate('Y-m-d H:i:s', strtotime($local . ' UTC') + 6 * 3600);
}
function get_posts($args) {""",
).replace("2024-03-17 10:30:00", "2024-03-16 23:30:00")


def test_zero_gmt_keeps_local_service_day_across_midnight(tmp_path: Path) -> None:
    """A 23:30 local service converts to the next UTC day for published_at, but the
    exported service date must stay on the local day."""
    wp_load = tmp_path / "wp-load.php"
    wp_load.write_text(STUB_WP_LOAD_TZ)
    out = tmp_path / "out.jsonl"
    result = run_php([str(EXPORTER), f"--wp-load={wp_load}", f"--out={out}"])
    assert result.returncode == 0, result.stderr
    row = json.loads(out.read_text().splitlines()[0])
    assert row["date"] == "2024-03-16"
    assert row["published_at"].startswith("2024-03-17T")


STUB_WP_LOAD_ENTITIES = (
    STUB_WP_LOAD.replace(
        "function wp_get_post_terms($post_id, $taxonomy, $args = []) { return []; }",
        """function wp_get_post_terms($post_id, $taxonomy, $args = []) {
    if ($taxonomy === 'ctc_sermon_series') {
        return ['Eve of the Circumcision &amp; Name of Jesus'];
    }
    if ($taxonomy === 'ctc_sermon_speaker') {
        return ['Rev. Example &amp; Co.'];
    }
    return [];
}""",
    )
    .replace(
        "function get_the_title($post_id) { return 'Sample Sermon'; }",
        "function get_the_title($post_id) { return 'Fish &amp; Bread'; }",
    )
    .replace(
        "$post->post_content = '<p>Body</p>';",
        "$post->post_content = '<p>First&#13;</p><p>Second' . chr(13) . "
        "'Third</p><p>Corrupted &amp;#13;</p>';",
    )
)


def test_export_decodes_native_entities_once_and_normalizes_line_endings(
    tmp_path: Path,
) -> None:
    """Native WordPress entities decode once; pre-corrupted double-encoded transcript
    text is not repaired in the exporter, while real carriage returns stay line breaks."""
    wp_load = tmp_path / "wp-load.php"
    wp_load.write_text(STUB_WP_LOAD_ENTITIES)
    out = tmp_path / "out.jsonl"
    result = run_php([str(EXPORTER), f"--wp-load={wp_load}", f"--out={out}"])
    assert result.returncode == 0, result.stderr
    row = json.loads(out.read_text().splitlines()[0])
    assert row["title"] == "Fish & Bread"
    assert row["series"] == "Eve of the Circumcision & Name of Jesus"
    assert row["preacher"] == "Rev. Example & Co."
    transcript = row["transcript_markdown"]
    assert "\r" not in transcript
    assert "Second\nThird" in transcript
    assert "SecondThird" not in transcript
    assert "Corrupted &#13;" in transcript
