# SPDX-License-Identifier: AGPL-3.0-only
"""Documentation-integrity checker (stdlib only).

Validates, for the Markdown documentation set:

- expected documentation roots and files exist and the scan is non-empty;
- relative Markdown links resolve to real files, and ``#anchor`` fragments
  match a heading in the target document;
- ``docs/adr/`` records have unique ``NNNN`` IDs and stay in sync with the
  index in ``docs/adr/README.md`` (no unindexed ADRs, no dead index links);
- case-sensitive retired terminology: the exact string ``Georg Passwords``
  (the retired product name) is forbidden — use ``Georg Vault`` — while
  lowercase ``Georg passwords`` (local Media login passwords) is fine.

Run with: `uv run python scripts/check_docs.py`
"""

import re
import sys
from pathlib import Path

EXPECTED_FILES = (
    "AGENTS.md",
    "README.md",
    "docs/architecture.md",
    "docs/ARCHITECT-CHARTER.md",
    "docs/adr/README.md",
    "docs/open-questions.md",
    "docs/recovery-findings.md",
)
ADR_DIR = "docs/adr"
RETIRED_TERM = "Georg Passwords"

# Documented narrow exceptions: (repo-relative path, exact substring) pairs whose
# occurrence of otherwise-failing content is intentional, with the reason inline.
# Keep empty unless a real exception is needed; each entry must say why.
EXCEPTIONS: tuple[tuple[str, str], ...] = ()

LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)[^)]*\)")
# Reference definitions may be indented at most 3 spaces; deeper indent is an
# indented code block in CommonMark, not a definition.
REFDEF_RE = re.compile(r"^[ \t]{0,3}\[([^\]]+)\]:[ \t]*(?:\n[ \t]*)?(\S+)", re.MULTILINE)
REFUSE_RE = re.compile(r"(?<!!)\[[^\]]+\]\[([^\]]*)\]")
HEADING_RE = re.compile(r"^#{1,6}\s+(.*?)\s*#*\s*$", re.MULTILINE)
ADR_FILE_RE = re.compile(r"^(\d{4})-.+\.md$")
FENCE_RE = re.compile(r"^(```|~~~)", re.MULTILINE)


def strip_code_fences(text: str) -> str:
    """Remove fenced code blocks so links/headings in examples are not checked."""
    lines = text.splitlines(keepends=True)
    out = []
    in_fence = False
    for line in lines:
        if FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(line)
    return "".join(out)


def anchor_slug(heading: str) -> str:
    """GitHub-style anchor slug for a heading line."""
    text = heading.strip().lower()
    text = re.sub(r"[`*\[\]]", "", text)
    text = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE)
    return re.sub(r"\s+", "-", text.strip())


def heading_anchors(text: str) -> set[str]:
    """All GitHub-style anchors for a document, numbering repeated headings."""
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    for heading in HEADING_RE.findall(strip_code_fences(text)):
        slug = anchor_slug(heading)
        n = counts.get(slug, 0)
        counts[slug] = n + 1
        anchors.add(slug if n == 0 else f"{slug}-{n}")
    return anchors


def link_targets(text: str) -> list[str]:
    """Rendered link destinations: inline links plus reference-style links.

    A reference definition only counts when its label is actually used — GitHub
    renders no link for an unused definition. Footnotes (`[^label]`) are not
    links. Angle-bracket destinations are unwrapped. Duplicate targets are
    harmless: every destination is validated the same way.
    """
    body = strip_code_fences(text)
    targets = list(LINK_RE.findall(body))

    def normalize(label: str) -> str:
        # GitHub matches reference labels case-insensitively with whitespace collapsed.
        return " ".join(label.split()).lower()

    definitions: dict[str, str] = {}
    for raw_label, target in REFDEF_RE.findall(body):
        if raw_label.startswith("^"):
            continue  # footnote definition, not a link
        # On duplicate labels GitHub renders the first definition.
        definitions.setdefault(normalize(raw_label), target)
    # Usage scanning must not see the definition lines themselves: a leading
    # `[label]:` line is not a rendered use of the label.
    usage_body = re.sub(r"^[ \t]{0,3}\[[^\]]+\]:[^\n]*$", "", body, flags=re.MULTILINE)
    # Full and collapsed reference usages: [text][label] and [text][].
    for m in re.finditer(r"(?<!!)\[([^\]]+)\]\[([^\]]*)\]", usage_body):
        label = normalize(m.group(2) or m.group(1))
        if label in definitions:
            targets.append(definitions[label])
    # Shortcut reference usages: [label] not followed by ( or [.
    for m in re.finditer(r"(?<!!)\[([^\]]+)\](?!\(|\[)", usage_body):
        label = normalize(m.group(1))
        if label in definitions:
            targets.append(definitions[label])
    return [r[1:-1] if r.startswith("<") and r.endswith(">") else r for r in targets]


def markdown_files(root: Path) -> list[Path]:
    files = [p for p in sorted(root.glob("*.md"))]
    docs = root / "docs"
    if docs.is_dir():
        files.extend(sorted(docs.rglob("*.md")))
    return files


def check_expected(root: Path) -> list[str]:
    problems = []
    for rel in EXPECTED_FILES:
        if not (root / rel).is_file():
            problems.append(f"missing expected file: {rel}")
    if not (root / ADR_DIR).is_dir():
        problems.append(f"missing expected directory: {ADR_DIR}")
    return problems


def check_links(root: Path, files: list[Path]) -> list[str]:
    problems = []
    for path in files:
        text = path.read_text(encoding="utf-8")
        for raw in link_targets(text):
            target = raw.split("#", 1)[0]
            anchor = raw.split("#", 1)[1] if "#" in raw else ""
            if re.match(r"^[a-z][a-z0-9+.-]*:", raw, re.IGNORECASE):
                continue  # external URL or mailto
            if not target:  # in-page anchor
                dest = path
            else:
                dest = (path.parent / target).resolve()
                if not dest.exists():
                    problems.append(f"{path.relative_to(root)}: broken link: {raw}")
                    continue
            if (
                anchor
                and dest.suffix == ".md"
                and dest.is_file()
                and anchor not in heading_anchors(dest.read_text(encoding="utf-8"))
            ):
                problems.append(f"{path.relative_to(root)}: broken anchor: {raw}")
    return problems


def check_adr_index(root: Path) -> list[str]:
    problems = []
    adr_dir = root / ADR_DIR
    if not adr_dir.is_dir():
        return [f"missing expected directory: {ADR_DIR}"]
    ids: dict[str, Path] = {}
    records = []
    for path in sorted(adr_dir.iterdir()):
        m = ADR_FILE_RE.match(path.name)
        if not m:
            continue
        records.append(path)
        if m.group(1) in ids:
            first = ids[m.group(1)].name
            problems.append(f"duplicate ADR ID {m.group(1)}: {path.name} and {first}")
        ids[m.group(1)] = path
    readme = adr_dir / "README.md"
    if readme.is_file():
        index_text = readme.read_text(encoding="utf-8")
        indexed = {
            raw.split("#", 1)[0].removeprefix("./").removeprefix("<").removesuffix(">")
            for raw in link_targets(index_text)
        }
        for record in records:
            if record.name not in indexed:
                problems.append(f"unindexed ADR: {record.name} (not linked in {ADR_DIR}/README.md)")
        for link in indexed:
            if ADR_FILE_RE.match(link) and not (adr_dir / link).exists():
                problems.append(f"dead ADR index link: {link}")
    return problems


def check_retired_terms(root: Path, files: list[Path]) -> list[str]:
    problems = []
    exceptions: dict[Path, list[str]] = {}
    for rel, needle in EXCEPTIONS:
        exceptions.setdefault(root / rel, []).append(needle)
    for path in files:
        text = path.read_text(encoding="utf-8")
        for needle in exceptions.get(path, []):
            text = text.replace(needle, "")
        if RETIRED_TERM in text:
            problems.append(
                f"{path.relative_to(root)}: retired term '{RETIRED_TERM}' — use 'Georg Vault' "
                "(lowercase 'Georg passwords' for local Media login passwords is fine)"
            )
    return problems


def check_all(root: Path) -> tuple[list[str], int]:
    """Return (problems, scanned markdown count)."""
    problems = check_expected(root)
    files = markdown_files(root)
    if len(files) == 0:
        problems.append("empty scan: no Markdown files found")
        return problems, 0
    problems += check_links(root, files)
    if (root / ADR_DIR).is_dir():
        problems += check_adr_index(root)
    problems += check_retired_terms(root, files)
    return problems, len(files)


def main() -> int:
    problems, scanned = check_all(Path.cwd())
    print(f"scanned {scanned} Markdown files")
    for problem in problems:
        print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
