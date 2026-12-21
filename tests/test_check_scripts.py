# SPDX-License-Identifier: AGPL-3.0-only
"""Failing-fixture tests for scripts/check_spdx.py and scripts/check_licenses.py."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import check_licenses
import check_spdx

SPDX = "# SPDX-License-Identifier: AGPL-3.0-only\n"
PHP_SPDX = "// SPDX-License-Identifier: AGPL-3.0-only\n"
PHP_WP = "// SPDX-License-Identifier: GPL-2.0-or-later\n"


def make_tree(root: Path, header: str = SPDX) -> None:
    for d in check_spdx.ROOTS:
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "wordpress").mkdir(exist_ok=True)
    (root / "src" / "ok.py").write_text(header + "x = 1\n")
    (root / "wordpress" / "ok.php").write_text(PHP_WP + "<?php\n")
    (root / "contrib" / "ok.php").write_text(PHP_SPDX + "<?php\n")


def test_spdx_passes_on_clean_tree(tmp_path: Path) -> None:
    make_tree(tmp_path)
    missing, py, php = check_spdx.scan_headers(tmp_path)
    assert missing == []
    assert py > 0
    assert php > 0


def test_spdx_fails_on_missing_header(tmp_path: Path) -> None:
    make_tree(tmp_path, header='"""no header."""\n')
    missing, _, _ = check_spdx.scan_headers(tmp_path)
    assert tmp_path / "src" / "ok.py" in missing


def test_spdx_fails_on_missing_root(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "src" / "ok.py").unlink()
    (tmp_path / "src").rmdir()
    try:
        check_spdx.scan_headers(tmp_path)
        raise AssertionError("expected FileNotFoundError")
    except FileNotFoundError:
        pass


def test_spdx_main_fails_on_zero_scanned_files(tmp_path: Path, monkeypatch) -> None:
    for d in check_spdx.ROOTS:
        (tmp_path / d).mkdir(parents=True, exist_ok=True)
    (tmp_path / "wordpress").mkdir()
    monkeypatch.chdir(tmp_path)
    assert check_spdx.main() == 1


def test_spdx_real_repo_nonzero() -> None:
    root = Path(__file__).resolve().parent.parent
    missing, py, php = check_spdx.scan_headers(root)
    assert missing == []
    assert py > 0 and php > 0


def pkg(name: str, license_text: str) -> dict[str, str]:
    return {"Name": name, "Version": "1.0", "License": license_text}


def test_licenses_passes_on_allowed() -> None:
    bad, checked = check_licenses.disallowed_packages([pkg("a", "MIT"), pkg("b", "Apache-2.0")])
    assert bad == []
    assert checked == 2


def test_licenses_fails_on_zero_checked() -> None:
    _bad, checked = check_licenses.disallowed_packages([])
    assert checked == 0
    _bad2, checked2 = check_licenses.disallowed_packages([pkg("georg", "AGPL-3.0")])
    assert checked2 == 0  # ignored packages never count as a real scan


def test_licenses_fails_on_disallowed() -> None:
    bad, _ = check_licenses.disallowed_packages([pkg("evil", "Proprietary")])
    assert len(bad) == 1
    assert bad[0]["Name"] == "evil"


def test_licenses_known_license_override() -> None:
    bad, _ = check_licenses.disallowed_packages([pkg("namex", "UNKNOWN")])
    assert bad == []
