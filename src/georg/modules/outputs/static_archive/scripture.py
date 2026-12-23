# SPDX-License-Identifier: AGPL-3.0-only
"""Pure Scripture-reference splitting, parsing, and verse-range arithmetic.

The parser is deliberately self-contained so the output module stays independent of
processors and so the same compact book table can be embedded in the browser search
script. References are encoded as integers `book * 1_000_000 + chapter * 1_000 +
verse`; open-ended chapter and book spans use verse/chapter 999 as the inclusive end.
"""

import re
from dataclasses import dataclass

CHAPTER_COUNTS: tuple[int, ...] = (
    50,
    40,
    27,
    36,
    34,
    24,
    21,
    4,
    31,
    24,
    22,
    25,
    29,
    36,
    10,
    13,
    10,
    42,
    150,
    31,
    12,
    8,
    66,
    52,
    5,
    48,
    12,
    14,
    3,
    9,
    1,
    4,
    7,
    3,
    3,
    3,
    2,
    14,
    4,
    28,
    16,
    24,
    21,
    28,
    16,
    16,
    13,
    6,
    6,
    4,
    4,
    5,
    3,
    6,
    4,
    3,
    1,
    13,
    5,
    5,
    3,
    5,
    1,
    1,
    1,
    22,
)

CANONICAL_BOOKS: tuple[str, ...] = (
    "Genesis",
    "Exodus",
    "Leviticus",
    "Numbers",
    "Deuteronomy",
    "Joshua",
    "Judges",
    "Ruth",
    "1 Samuel",
    "2 Samuel",
    "1 Kings",
    "2 Kings",
    "1 Chronicles",
    "2 Chronicles",
    "Ezra",
    "Nehemiah",
    "Esther",
    "Job",
    "Psalms",
    "Proverbs",
    "Ecclesiastes",
    "Song of Solomon",
    "Isaiah",
    "Jeremiah",
    "Lamentations",
    "Ezekiel",
    "Daniel",
    "Hosea",
    "Joel",
    "Amos",
    "Obadiah",
    "Jonah",
    "Micah",
    "Nahum",
    "Habakkuk",
    "Zephaniah",
    "Haggai",
    "Zechariah",
    "Malachi",
    "Matthew",
    "Mark",
    "Luke",
    "John",
    "Acts",
    "Romans",
    "1 Corinthians",
    "2 Corinthians",
    "Galatians",
    "Ephesians",
    "Philippians",
    "Colossians",
    "1 Thessalonians",
    "2 Thessalonians",
    "1 Timothy",
    "2 Timothy",
    "Titus",
    "Philemon",
    "Hebrews",
    "James",
    "1 Peter",
    "2 Peter",
    "1 John",
    "2 John",
    "3 John",
    "Jude",
    "Revelation",
)

_EXTRA_ALIASES: dict[int, tuple[str, ...]] = {
    1: ("gen", "ge", "gn"),
    2: ("ex", "exod", "exo"),
    3: ("lev", "le", "lv", "levi"),
    4: ("num", "nu", "nm", "numb"),
    5: ("deut", "de", "dt", "deu"),
    6: ("josh", "jos", "jsh"),
    7: ("judg", "jdg", "jg", "judges"),
    8: ("ru", "rth"),
    9: ("1sam", "1sm", "1sa", "firstsamuel", "isamuel"),
    10: ("2sam", "2sm", "2sa", "secondsamuel", "iisamuel"),
    11: ("1kgs", "1kin", "firstkings", "ikings"),
    12: ("2kgs", "2kin", "secondkings", "iikings"),
    13: ("1chr", "1chron", "firstchronicles", "ichronicles"),
    14: ("2chr", "2chron", "secondchronicles", "iichronicles"),
    15: ("ezr", "ez"),
    16: ("neh", "ne"),
    17: ("est", "esth", "es"),
    18: ("jb",),
    19: ("ps", "psalm", "psalms", "psm", "pss"),
    20: ("prov", "pro", "pr", "proverbs"),
    21: ("eccl", "ecc", "eccles", "ecclesiastes", "qoh", "qoheleth"),
    22: ("song", "songofsongs", "songofsolomon", "sos", "cant", "canticles"),
    23: ("isa", "is"),
    24: ("jer", "je", "jr"),
    25: ("lam", "la"),
    26: ("ezek", "eze", "ezk"),
    27: ("dan", "da", "dn"),
    28: ("hos", "ho"),
    29: ("jl", "joe"),
    30: ("am", "amo"),
    31: ("obad", "ob", "oba"),
    32: ("jon", "jnh"),
    33: ("mic", "mc"),
    34: ("nah", "na"),
    35: ("hab", "hb"),
    36: ("zeph", "zep"),
    37: ("hag", "hg"),
    38: ("zech", "zec"),
    39: ("mal", "ml"),
    40: ("matt", "mt"),
    41: ("mk", "mr"),
    42: ("lk", "lu"),
    43: ("jn", "jhn"),
    44: ("act", "ac"),
    45: ("rom", "ro", "rm"),
    46: ("1cor", "firstcorinthians", "icorinthians"),
    47: ("2cor", "secondcorinthians", "iicorinthians"),
    48: ("gal", "ga"),
    49: ("eph",),
    50: ("phil", "php"),
    51: ("col",),
    52: ("1thess", "firstthessalonians", "ithessalonians"),
    53: ("2thess", "secondthessalonians", "iithessalonians"),
    54: ("1tim", "firsttimothy", "itimothy"),
    55: ("2tim", "secondtimothy", "iitimothy"),
    56: ("tit", "ti"),
    57: ("philem", "phlm", "phm"),
    58: ("heb",),
    59: ("jas", "jam", "ja"),
    60: ("1pet", "firstpeter", "ipeter"),
    61: ("2pet", "secondpeter", "iipeter"),
    62: ("1jn", "firstjohn", "ijohn"),
    63: ("2jn", "secondjohn", "iijohn"),
    64: ("3jn", "thirdjohn", "iiijohn"),
    65: ("jud",),
    66: ("rev", "apoc", "apocalypse"),
}

_DASHES = re.compile("[-\u2010\u2011\u2012\u2013\u2014\u2212]")
_SINGLE_CHAPTER_BOOKS = frozenset(
    number for number, chapters in enumerate(CHAPTER_COUNTS, start=1) if chapters == 1
)


def _compact(text: str) -> str:
    dotted_verses = re.sub(r"(?<=\d)\s*\.\s*(?=\d)", ":", text)
    spaced_verses = re.sub(r"(?<=\d)\s+(?=\d)", ":", dotted_verses)
    normalized = _DASHES.sub("-", spaced_verses).lower()
    return "".join(char for char in normalized if char.isalnum() or char in ":-+,")


def _numbered_variants(name: str) -> tuple[str, ...]:
    variants = [name]
    variants_by_prefix = (
        ("1 ", "i ", "first "),
        ("2 ", "ii ", "second "),
        ("3 ", "iii ", "third "),
    )
    for prefix, roman, word in variants_by_prefix:
        if name.startswith(prefix):
            stem = name[len(prefix) :]
            variants.extend((roman + stem, word + stem, prefix.strip() + stem))
    return tuple(variants)


def _build_book_numbers() -> dict[str, int]:
    aliases: dict[str, int] = {}
    for number, canonical in enumerate(CANONICAL_BOOKS, start=1):
        for alias in (*_numbered_variants(canonical), *_EXTRA_ALIASES.get(number, ())):
            aliases.setdefault(_compact(alias), number)
    return aliases


BOOK_NUMBERS: dict[str, int] = _build_book_numbers()
_BOOK_KEYS = tuple(sorted(BOOK_NUMBERS, key=len, reverse=True))


@dataclass(frozen=True)
class ScriptureRange:
    """One parsed reference encoded as inclusive numeric endpoints."""

    book: int
    start_chapter: int
    start_verse: int
    end_chapter: int
    end_verse: int

    @property
    def start(self) -> int:
        return self.book * 1_000_000 + self.start_chapter * 1_000 + self.start_verse

    @property
    def end(self) -> int:
        return self.book * 1_000_000 + self.end_chapter * 1_000 + self.end_verse

    def pair(self) -> list[int]:
        return [self.start, self.end]


def _book_match(text: str) -> tuple[int, str] | None:
    compact = _compact(text)
    for key in _BOOK_KEYS:
        if compact.startswith(key):
            return BOOK_NUMBERS[key], compact[len(key) :]
    return None


def starts_with_book(text: str) -> bool:
    """Whether text begins with a recognized Bible book name or abbreviation."""
    matched = _book_match(text)
    if matched is None:
        return False
    _book, rest = matched
    return not rest or rest[0].isdigit()


def split_reference_text(text: str) -> list[str]:
    """Split one metadata string into independently meaningful references.

    Semicolons always separate references. A comma separates references only when the
    following text starts with a recognized book; commas inside same-book verse lists
    (`John 3:16, 18`) therefore stay intact.
    """
    references: list[str] = []
    for semicolon_part in text.split(";"):
        pieces = semicolon_part.split(",")
        current = ""
        for piece in pieces:
            piece = piece.strip()
            if not piece:
                continue
            if current and starts_with_book(piece):
                references.append(current.strip())
                current = piece
            else:
                current = f"{current}, {piece}" if current else piece
        if current:
            references.append(current.strip())
    return references


def split_scripture_references(values: object) -> list[str]:
    """Normalize arbitrary metadata Scripture input into individual reference strings."""
    if isinstance(values, str):
        raw_values: list[object] = [values]
    elif isinstance(values, (list, tuple)):
        raw_values = list(values)
    else:
        return []
    references: list[str] = []
    for value in raw_values:
        if value is None:
            continue
        references.extend(split_reference_text(str(value)))
    return references


_REFERENCE_NUMBERS = re.compile(r"(\d+)(?::(\d+)[a-z]?)?(?:-(\d+)[a-z]?(?::(\d+)[a-z]?)?)?")


def _valid_chapter(value: int) -> bool:
    return 1 <= value <= 999


def _valid_verse(value: int) -> bool:
    return 0 <= value <= 999


def _ordered_range(
    book: int, start_chapter: int, start_verse: int, end_chapter: int, end_verse: int
) -> ScriptureRange | None:
    if (end_chapter, end_verse) < (start_chapter, start_verse):
        return None
    return ScriptureRange(book, start_chapter, start_verse, end_chapter, end_verse)


def _parse_numbered_part(book: int, rest: str) -> ScriptureRange | None:
    if not rest:
        return ScriptureRange(book, 1, 1, 999, 999)
    numbers = _REFERENCE_NUMBERS.fullmatch(rest)
    if numbers is None:
        return None
    chapter_text, verse_text, end_chapter_text, end_verse_text = numbers.groups()
    chapter = int(chapter_text)
    if not _valid_chapter(chapter):
        return None
    if verse_text is None and end_chapter_text is None:
        if book in _SINGLE_CHAPTER_BOOKS and chapter > 1:
            return ScriptureRange(book, 1, chapter, 1, chapter)
        return ScriptureRange(book, chapter, 1, chapter, 999)
    if verse_text is not None and end_chapter_text is None:
        verse = int(verse_text)
        if not _valid_verse(verse):
            return None
        return ScriptureRange(book, chapter, verse, chapter, verse)
    if end_chapter_text is None:
        return None
    end_chapter = int(end_chapter_text)
    if verse_text is None and end_verse_text is None:
        if book in _SINGLE_CHAPTER_BOOKS:
            if not _valid_verse(end_chapter):
                return None
            return _ordered_range(book, 1, chapter, 1, end_chapter)
        if not _valid_chapter(end_chapter):
            return None
        return _ordered_range(book, chapter, 1, end_chapter, 999)
    if verse_text is not None and end_verse_text is None:
        verse = int(verse_text)
        if not _valid_verse(verse) or not _valid_verse(end_chapter):
            return None
        return _ordered_range(book, chapter, verse, chapter, end_chapter)
    if not _valid_chapter(end_chapter):
        return None
    if verse_text is None and end_verse_text is not None:
        end_verse = int(end_verse_text)
        if not _valid_verse(end_verse):
            return None
        return _ordered_range(book, chapter, 1, end_chapter, end_verse)
    if verse_text is not None and end_verse_text is not None:
        verse = int(verse_text)
        end_verse = int(end_verse_text)
        if not _valid_verse(verse) or not _valid_verse(end_verse):
            return None
        return _ordered_range(book, chapter, verse, end_chapter, end_verse)
    return None


def parse_reference_parts(text: str) -> list[ScriptureRange]:
    """All verse spans in one reference, including same-book comma continuations."""
    matched = _book_match(text.strip())
    if matched is None:
        return []
    book, rest = matched
    segments = rest.split(",")
    first = _parse_numbered_part(book, segments[0])
    if first is None:
        return []
    parsed = [first]
    current_chapter = first.end_chapter
    for segment in segments[1:]:
        if not segment:
            return []
        if ":" in segment:
            continued = _parse_numbered_part(book, segment)
        else:
            continued_match = re.fullmatch(r"(\d+)[a-z]?(?:-(\d+)[a-z]?)?", segment)
            if continued_match is None:
                return []
            start = int(continued_match.group(1))
            end = int(continued_match.group(2) or start)
            if not _valid_verse(start) or not _valid_verse(end):
                return []
            continued = _ordered_range(book, current_chapter, start, current_chapter, end)
        if continued is None:
            return []
        parsed.append(continued)
        current_chapter = continued.end_chapter
    return parsed


def parse_reference(text: str) -> ScriptureRange | None:
    """Parse the first span of one book/chapter/verse/range reference.

    Supported forms include `Isaiah`, `Isaiah 40`, `Isaiah 40:1`, `Isaiah 40:1-11`,
    cross-chapter `Isaiah 40:1-41:5`, chapter ranges such as `Isaiah 40-41`, and
    verse ranges in single-chapter books such as `Jude 1-5`.
    """
    parts = parse_reference_parts(text)
    return parts[0] if parts else None


def parse_references(text: str) -> list[ScriptureRange]:
    """All parseable references in a combined Scripture/search string."""
    parsed: list[ScriptureRange] = []
    for reference in split_reference_text(text):
        parsed.extend(parse_reference_parts(reference))
    return parsed


def encoded_ranges(references: object) -> list[list[int]]:
    """Inclusive numeric pairs for all parseable references in metadata input."""
    split = split_scripture_references(references)
    return [parsed.pair() for parsed in parse_references("; ".join(split))]


def overlaps(first: list[int], second: list[int]) -> bool:
    """The inclusive interval-overlap predicate mirrored in browser JavaScript."""
    return first[0] <= second[1] and second[0] <= first[1]
