# SPDX-License-Identifier: AGPL-3.0-only
"""Dependency-boundary tests for the Lambda-deployable package."""

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "src" / "georg" / "dial_a_sermon"
FORBIDDEN_PREFIXES = ("georg.db", "georg.web", "georg.pipeline")


def imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules.add(node.module)
    return modules


def test_dial_a_sermon_uses_only_stdlib_and_avoids_georg_internals() -> None:
    files = sorted(PACKAGE.glob("*.py"))
    assert len(files) >= 5
    for path in files:
        for module in imported_modules(path):
            if module.startswith(FORBIDDEN_PREFIXES):
                raise AssertionError(f"{path.name} imports forbidden module {module}")
            if module.startswith(("datetime", "typing", "dataclasses")):
                continue
            top_level = module.split(".", 1)[0]
            assert top_level in sys.stdlib_module_names, f"{path.name}: {module}"


def test_package_byte_size_is_suitable_for_direct_lambda_upload() -> None:
    total = sum(path.stat().st_size for path in PACKAGE.glob("*.py"))
    assert 0 < total < 200_000
