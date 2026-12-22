# SPDX-License-Identifier: AGPL-3.0-only
"""Pure Scripture-reference splitting, parsing, and overlap tests."""

from georg.modules.outputs.static_archive.scripture import (
    encoded_ranges,
    overlaps,
    parse_reference,
    parse_references,
    split_scripture_references,
)


def pairs(text: str) -> list[list[int]]:
    return [parsed.pair() for parsed in parse_references(text)]


def test_combined_scripture_strings_split_on_semicolon_and_book_comma() -> None:
    assert split_scripture_references("Isaiah 40:1-11; Matthew 11:2-11") == [
        "Isaiah 40:1-11",
        "Matthew 11:2-11",
    ]
    assert split_scripture_references("Isaiah 40:1-11, Matthew 11:2-11") == [
        "Isaiah 40:1-11",
        "Matthew 11:2-11",
    ]


def test_same_book_comma_verse_lists_stay_intact_and_parse() -> None:
    assert split_scripture_references("John 3:16, 18") == ["John 3:16, 18"]
    assert split_scripture_references("1 Corinthians 13:1-4, 13") == ["1 Corinthians 13:1-4, 13"]
    assert pairs("John 3:16, 18") == [[43003016, 43003016], [43003018, 43003018]]
    assert pairs("1 Corinthians 13:1-4, 13") == [
        [46013001, 46013004],
        [46013013, 46013013],
    ]


def test_verse_ranges_overlap_inclusively() -> None:
    first = parse_reference("Isaiah 40:1-11")
    overlapping = parse_reference("Isaiah 40:10-30")
    query = parse_reference("Isaiah 40:5-10")
    disjoint = parse_reference("Isaiah 40:12-30")
    assert first is not None and overlapping is not None and query is not None
    assert disjoint is not None
    assert overlaps(first.pair(), overlapping.pair())
    assert overlaps(first.pair(), query.pair())
    assert overlaps(overlapping.pair(), query.pair())
    assert not overlaps(first.pair(), disjoint.pair())


def test_whole_chapter_and_whole_book_parse_as_open_ended_ranges() -> None:
    assert pairs("Isaiah 40") == [[23040001, 23040999]]
    assert pairs("Romans") == [[45001001, 45999999]]
    assert overlaps([23040001, 23040999], [23040010, 23040030])
    assert overlaps([45001001, 45999999], [45008001, 45008039])


def test_cross_chapter_single_chapter_books_and_abbreviations() -> None:
    assert pairs("Isaiah 40:1-41:5") == [[23040001, 23041005]]
    assert pairs("Jude 1-5") == [[65001001, 65001005]]
    assert pairs("Philemon 4-7") == [[57001004, 57001007]]
    assert pairs("Matt 11:2-11") == pairs("Matthew 11:2-11")
    assert pairs("Ps 23") == pairs("Psalm 23") == pairs("Psalms 23")
    assert pairs("1 Cor 13:1-4") == pairs("1 Corinthians 13:1-4")


def test_unicode_dashes_and_case_insensitive_books() -> None:
    assert pairs("isaiah 40:1\u201311") == pairs("ISAIAH 40:1-11")
    assert pairs("John 3:16\u201018") == pairs("John 3:16-18")
    assert pairs("Mt 11:2\u201411") == pairs("Matthew 11:2-11")


def test_encoded_ranges_cover_each_individual_reference() -> None:
    assert encoded_ranges("Isaiah 40:1-11, Matthew 11:2-11") == [
        [23040001, 23040011],
        [40011002, 40011011],
    ]


def test_verse_letter_suffixes_do_not_hide_comma_continuations() -> None:
    assert pairs("Acts 2:14a, 22-36") == [[44002014, 44002014], [44002022, 44002036]]


def test_dotted_verse_notation_and_alternate_chapter_versification() -> None:
    assert pairs("John 3.16") == [[43003016, 43003016]]
    assert pairs("John 3. 16") == [[43003016, 43003016]]
    assert pairs("John 3 16") == [[43003016, 43003016]]
    assert pairs("John 3:16-24") == [[43003016, 43003024]]
    assert pairs("Joel 4:9-16") == [[29004009, 29004016]]
    assert parse_reference("John 0") is None


def test_overlarge_numeric_positions_do_not_collide_across_books() -> None:
    assert pairs("John 10 16") == [[43010016, 43010016]]
    assert parse_references("John 3:1000") == []
    assert parse_reference("John 999") is not None


def test_psalm_superscription_verse_zero_and_reversed_ranges() -> None:
    assert pairs("Psalm 51:0-2") == [[19051000, 19051002]]
    assert parse_references("Isaiah 41-40") == []
    assert parse_references("John 3:16-15") == []
