# SPDX-License-Identifier: AGPL-3.0-only
"""Fail if a Python or PHP source file lacks the project's SPDX identifier line."""

import sys
from pathlib import Path

HEADER = "# SPDX-License-Identifier: AGPL-3.0-only"
PHP_HEADER = "// SPDX-License-Identifier: AGPL-3.0-only"
# georg-bridge is GPL-2.0-or-later, like WordPress, so it can be listed on WordPress.org.
WORDPRESS_HEADER = "// SPDX-License-Identifier: GPL-2.0-or-later"
ROOTS = ("src", "tests", "scripts", "deploy", "contrib")
PHP_ROOTS = {"wordpress": WORDPRESS_HEADER, "contrib": PHP_HEADER}


def scan_headers(root: Path) -> tuple[list[Path], int, int]:
    """Return (files missing their SPDX header, scanned Python count, scanned PHP count).

    Raises FileNotFoundError for an expected root that does not exist, so a
    missing directory can never silently produce a passing empty scan.
    """
    missing: list[Path] = []
    python_count = 0
    php_count = 0
    for top in ROOTS:
        base = root / top
        if not base.is_dir():
            raise FileNotFoundError(f"expected directory missing: {base}")
        for path in sorted(base.rglob("*.py")):
            python_count += 1
            head = path.read_text(encoding="utf-8").splitlines()[:3]
            if HEADER not in head:
                missing.append(path)
    for top, header in PHP_ROOTS.items():
        base = root / top
        if not base.is_dir():
            raise FileNotFoundError(f"expected directory missing: {base}")
        for path in sorted(base.rglob("*.php")):
            php_count += 1
            head = path.read_text(encoding="utf-8").splitlines()[:3]
            if header not in head:
                missing.append(path)
    return missing, python_count, php_count


def missing_header(root: Path) -> list[Path]:
    return scan_headers(root)[0]


def main() -> int:
    try:
        missing, python_count, php_count = scan_headers(Path.cwd())
    except FileNotFoundError as exc:
        print(exc)
        return 1
    if python_count == 0 or php_count == 0:
        print(
            f"empty scan: {python_count} Python files, {php_count} PHP files (both must be nonzero)"
        )
        return 1
    print(f"scanned {python_count} Python files and {php_count} PHP files")
    for path in missing:
        print(f"missing SPDX header: {path}")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
