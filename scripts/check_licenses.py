# SPDX-License-Identifier: AGPL-3.0-only
"""Fail if an installed runtime dependency has a license outside the allow-list.

Run with: `uv run --no-dev --with pip-licenses python scripts/check_licenses.py`
(add `--all-extras` to check optional extras too).
"""

import json
import subprocess
import sys
from typing import Any

ALLOWED_SUBSTRINGS = (
    "MIT",
    "BSD",
    "Apache",
    "ISC",
    "PSF",
    "Python Software Foundation",
    "MPL-2.0",
    "Mozilla Public License 2.0",
    "LGPL",
    "GPL-3.0",
    "GPLv3",
    "AGPL-3.0",
    "Unlicense",
    "The Unlicense",
    "CC0",
    "Zlib",
)
IGNORED_PACKAGES = {"georg", "pip-licenses", "prettytable", "wcwidth", "tomli"}
# Packages whose metadata omits the license; verified by reading their LICENSE files.
KNOWN_LICENSES = {
    "namex": "Apache-2.0",
    "pyannote-core": "MIT",
}


def disallowed_packages(packages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Return (packages with disallowed/unknown licenses, count of checked packages).

    A package is "checked" when it is neither ignored nor blank in the input, so a
    zero checked count means the scan never really ran and must fail.
    """
    bad = []
    checked = 0
    for pkg in packages:
        if pkg["Name"].lower() in IGNORED_PACKAGES:
            continue
        checked += 1
        license_text = KNOWN_LICENSES.get(pkg["Name"].lower(), pkg["License"])
        if not any(s in license_text for s in ALLOWED_SUBSTRINGS):
            bad.append(pkg)
    return bad, checked


def main() -> int:
    out = subprocess.run(
        [sys.executable, "-m", "piplicenses", "--format=json", "--from=mixed"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    bad, checked = disallowed_packages(json.loads(out))
    if checked == 0:
        print("empty scan: 0 non-ignored packages checked (piplicenses output was empty?)")
        return 1
    print(f"checked {checked} packages")
    for pkg in bad:
        print(f"disallowed or unknown license: {pkg['Name']} {pkg['Version']}: {pkg['License']}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
