# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for scripts/check_docs.py: the real repo passes, failing fixtures fail."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import check_docs


def make_tree(root: Path) -> None:
    """Minimal well-formed documentation tree."""
    (root / "docs" / "adr").mkdir(parents=True)
    for rel in check_docs.EXPECTED_FILES:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Title\n\nSome text.\n")
    (root / "docs" / "adr" / "0001-first.md").write_text("# 0001 First\n")
    (root / "docs" / "adr" / "README.md").write_text(
        "# ADRs\n\n## Index\n\n- [0001. First](0001-first.md)\n"
    )


def test_real_repo_passes() -> None:
    root = Path(__file__).resolve().parent.parent
    problems, scanned = check_docs.check_all(root)
    assert scanned > 0
    assert problems == []


def test_fails_on_broken_relative_link(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "docs" / "architecture.md").write_text("[x](missing-file.md)\n")
    problems, _ = check_docs.check_all(tmp_path)
    assert any("broken link" in p for p in problems)


def test_fails_on_broken_anchor(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "docs" / "architecture.md").write_text("[x](../AGENTS.md#no-such-heading)\n")
    problems, _ = check_docs.check_all(tmp_path)
    assert any("broken anchor" in p for p in problems)


def test_passes_on_valid_anchor(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "AGENTS.md").write_text("# Agents\n\n## Real Heading\n")
    (tmp_path / "docs" / "architecture.md").write_text("[x](../AGENTS.md#real-heading)\n")
    problems, _ = check_docs.check_all(tmp_path)
    assert problems == []


def test_fails_on_duplicate_adr_id(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "docs" / "adr" / "0001-second.md").write_text("# dup\n")
    problems, _ = check_docs.check_all(tmp_path)
    assert any("duplicate ADR ID" in p for p in problems)


def test_fails_on_unindexed_adr(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "docs" / "adr" / "0002-extra.md").write_text("# extra\n")
    problems, _ = check_docs.check_all(tmp_path)
    assert any("unindexed ADR" in p for p in problems)


def test_fails_on_dead_adr_index_link(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "docs" / "adr" / "README.md").write_text("- [0009. Gone](0009-gone.md)\n")
    problems, _ = check_docs.check_all(tmp_path)
    assert any("dead ADR index link" in p for p in problems)


def test_fails_on_exact_case_retired_term(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "docs" / "architecture.md").write_text("Georg Passwords is the old name.\n")
    problems, _ = check_docs.check_all(tmp_path)
    assert any("retired term" in p for p in problems)


def test_lowercase_georg_passwords_passes(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "docs" / "architecture.md").write_text("there are no Georg passwords here.\n")
    problems, _ = check_docs.check_all(tmp_path)
    assert problems == []


def test_fails_on_missing_expected_file(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "docs" / "open-questions.md").unlink()
    problems, _ = check_docs.check_all(tmp_path)
    assert any("missing expected file" in p for p in problems)


def test_fails_on_zero_scanned_files(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    problems, scanned = check_docs.check_all(tmp_path)
    assert scanned == 0
    assert any("empty scan" in p for p in problems)


def test_ignores_links_inside_code_fences(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "docs" / "architecture.md").write_text(
        "Example:\n\n```md\n[x](not-a-real-file.md)\n```\n"
    )
    problems, _ = check_docs.check_all(tmp_path)
    assert problems == []


def test_reference_style_link_target_checked(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "docs" / "architecture.md").write_text(
        "See [the guide][guide].\n\n[guide]: missing-file.md\n"
    )
    problems, _ = check_docs.check_all(tmp_path)
    assert any("broken link" in p for p in problems)


def test_valid_reference_style_link_passes(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "docs" / "architecture.md").write_text(
        "See [the guide][guide].\n\n[guide]: ../AGENTS.md\n"
    )
    problems, _ = check_docs.check_all(tmp_path)
    assert problems == []


def test_angle_bracket_destination_passes(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "docs" / "architecture.md").write_text("[x](<../AGENTS.md>)\n")
    problems, _ = check_docs.check_all(tmp_path)
    assert problems == []


def test_repeated_heading_numbered_anchor_passes(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "docs" / "extra.md").write_text("# Dup\n\ntext\n\n# Dup\n")
    (tmp_path / "docs" / "architecture.md").write_text("[x](extra.md#dup-1)\n")
    problems, _ = check_docs.check_all(tmp_path)
    assert problems == []


def test_adr_indexed_with_dot_slash_and_fragment_passes(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "docs" / "adr" / "README.md").write_text(
        "- [0001. First](./0001-first.md#status)\n"
    )
    problems, _ = check_docs.check_all(tmp_path)
    assert not any("unindexed" in p or "dead ADR" in p for p in problems)


def test_footnote_is_not_a_link(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "docs" / "architecture.md").write_text(
        "A claim.[^1]\n\n[^1]: Some note text that is not a link.\n"
    )
    problems, _ = check_docs.check_all(tmp_path)
    assert problems == []


def test_unused_reference_definition_is_not_an_index_entry(tmp_path: Path) -> None:
    make_tree(tmp_path)
    # Reference definition present but never used: GitHub renders no link,
    # so the ADR must count as unindexed.
    (tmp_path / "docs" / "adr" / "README.md").write_text("# ADRs\n\n[0001]: 0001-first.md\n")
    problems, _ = check_docs.check_all(tmp_path)
    assert any("unindexed ADR" in p for p in problems)


def test_used_reference_definition_indexes_adr(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "docs" / "adr" / "README.md").write_text(
        "# ADRs\n\n- [0001. First][0001]\n\n[0001]: 0001-first.md\n"
    )
    problems, _ = check_docs.check_all(tmp_path)
    assert problems == []


def test_duplicate_definition_first_wins(tmp_path: Path) -> None:
    make_tree(tmp_path)
    # GitHub renders the first definition; the first target is broken even
    # though the second exists, so validation must fail.
    (tmp_path / "docs" / "architecture.md").write_text(
        "See [the guide][guide].\n\n[guide]: missing-file.md\n[guide]: ../AGENTS.md\n"
    )
    problems, _ = check_docs.check_all(tmp_path)
    assert any("broken link" in p for p in problems)


def test_reference_label_whitespace_collapsed(tmp_path: Path) -> None:
    make_tree(tmp_path)
    # Discriminating both ways: the whitespace-collapsed match resolves the
    # definition target, so a valid target passes and a broken one fails.
    (tmp_path / "docs" / "architecture.md").write_text(
        "See [the guide][my  guide].\n\n[my guide]: ../AGENTS.md\n"
    )
    problems, _ = check_docs.check_all(tmp_path)
    assert problems == []
    (tmp_path / "docs" / "architecture.md").write_text(
        "See [the guide][my  guide].\n\n[my guide]: missing-file.md\n"
    )
    problems, _ = check_docs.check_all(tmp_path)
    assert any("broken link" in p for p in problems)


def test_indented_code_definition_is_not_a_definition(tmp_path: Path) -> None:
    make_tree(tmp_path)
    # The indented example repeats the label inside a code block; GitHub only
    # honors the real (unindented) definition, which is valid.
    (tmp_path / "docs" / "architecture.md").write_text(
        "See [the guide][guide].\n\nExample:\n\n"
        "    [guide]: missing-file.md\n\n[guide]: ../AGENTS.md\n"
    )
    problems, _ = check_docs.check_all(tmp_path)
    assert problems == []


def test_wrapped_reference_destination_checked(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "docs" / "architecture.md").write_text(
        "See [the guide][guide].\n\n[guide]:\n    missing-file.md\n"
    )
    problems, _ = check_docs.check_all(tmp_path)
    assert any("broken link" in p for p in problems)
