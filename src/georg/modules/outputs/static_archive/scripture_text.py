# SPDX-License-Identifier: AGPL-3.0-only
"""Lazy, offline World English Bible (WEB) passage lookup for the static archive.

The Public Domain WEB text ships as a gzipped JSON bundle inside the package
(`data/web.json.gz`), keyed by canonical book number -> chapter -> verse -> text.
It is loaded once per process through `importlib.resources`; lookups never touch
the network. Whole-book references and spans over `MAX_PASSAGE_VERSES` verses are
skipped so sermon pages stay compact and fast to render.
"""

import gzip
import json
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources
from typing import Any

from georg.modules.outputs.static_archive.scripture import (
    CHAPTER_COUNTS,
    ScriptureRange,
    parse_reference_parts,
    split_scripture_references,
)

TRANSLATION = "WEB"
MAX_PASSAGE_VERSES = 150

# Book data keyed by canonical book number ("1".."66"), then chapter, then verse.
VerseMap = dict[str, dict[str, dict[str, str]]]


@lru_cache(maxsize=1)
def _load_web() -> VerseMap:
    resource = (
        resources.files("georg.modules.outputs.static_archive")
        .joinpath("data")
        .joinpath("web.json.gz")
    )
    with resource.open("rb") as stream:
        payload = gzip.decompress(stream.read())
    data: VerseMap = json.loads(payload.decode("utf-8"))
    return data


@dataclass(frozen=True)
class PassageVerse:
    chapter: int
    verse: int
    text: str


@dataclass(frozen=True)
class ScripturePassage:
    reference: str
    translation: str
    verses: tuple[PassageVerse, ...]

    @property
    def text(self) -> str:
        return " ".join(verse.text for verse in self.verses)

    def json_dict(self) -> dict[str, Any]:
        return {
            "reference": self.reference,
            "translation": self.translation,
            "verses": [
                {"chapter": verse.chapter, "verse": verse.verse, "text": verse.text}
                for verse in self.verses
            ],
            "text": self.text,
        }


def _is_whole_book(span: ScriptureRange) -> bool:
    return span.start_chapter == 1 and span.start_verse == 1 and span.end_chapter == 999


def _span_verses(
    bible: VerseMap, span: ScriptureRange, budget: int
) -> tuple[list[PassageVerse], int]:
    """Collect verses for one span, clamped to real chapter/verse bounds.

    Returns the verses found and the remaining verse budget; callers treat a
    negative remaining budget as "too long, skip the reference".
    """
    book = bible.get(str(span.book))
    if book is None:
        return [], budget
    chapters = CHAPTER_COUNTS[span.book - 1]
    if span.start_chapter > chapters:
        return [], budget
    end_chapter = min(span.end_chapter, chapters)
    verses: list[PassageVerse] = []
    for chapter in range(span.start_chapter, end_chapter + 1):
        chapter_data = book.get(str(chapter))
        if not chapter_data:
            continue
        max_verse = max(int(number) for number in chapter_data)
        start_verse = span.start_verse if chapter == span.start_chapter else 1
        end_verse = span.end_verse if chapter == end_chapter else 999
        end_verse = min(end_verse, max_verse)
        for verse in range(start_verse, end_verse + 1):
            text = chapter_data.get(str(verse))
            if text is None:
                continue
            budget -= 1
            if budget < 0:
                return [], budget
            verses.append(PassageVerse(chapter, verse, text))
    return verses, budget


def lookup_reference(
    reference: str, max_verses: int = MAX_PASSAGE_VERSES
) -> ScripturePassage | None:
    """Resolve one reference string into WEB verses, or None when skipped.

    Bare whole-book references and spans longer than `max_verses` verses resolve
    to None; references that parse but do not exist in the canon also yield None.
    """
    spans = parse_reference_parts(reference)
    if not spans or any(_is_whole_book(span) for span in spans):
        return None
    bible = _load_web()
    verses: list[PassageVerse] = []
    budget = max_verses
    for span in spans:
        found, budget = _span_verses(bible, span, budget)
        verses.extend(found)
        if budget < 0:
            return None
    if not verses:
        return None
    return ScripturePassage(reference=reference, translation=TRANSLATION, verses=tuple(verses))


def lookup_passages(
    references: object, max_verses: int = MAX_PASSAGE_VERSES
) -> list[ScripturePassage]:
    """Resolve arbitrary sermon Scripture metadata into displayable WEB passages."""
    passages: list[ScripturePassage] = []
    for reference in split_scripture_references(references):
        passage = lookup_reference(reference, max_verses)
        if passage is not None:
            passages.append(passage)
    return passages
