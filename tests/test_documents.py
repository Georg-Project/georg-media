# SPDX-License-Identifier: AGPL-3.0-only
import logging
import zipfile
from pathlib import Path

import pytest
from docx_fixture import BULLETIN_1108, make_docx
from pdf_fixture import BULLETIN_PDF_PAGES, make_pdf

from georg.documents import docx_text, extract_text, is_supported, pdf_text
from georg.modules.processors.metadata import parse_header, parse_readings


def test_docx_paragraphs_runs_tabs_and_breaks(tmp_path: Path) -> None:
    path = make_docx(tmp_path / "a.docx", [["Holy Gospel", "Matthew 22:15\u201322"],
                                           ["a\tb", "c\nd"], []])  # fmt: skip
    assert docx_text(path) == "Holy GospelMatthew 22:15\u201322\na\tbc\nd\n"


def test_bulletin_1108_text(tmp_path: Path) -> None:
    text = docx_text(make_docx(tmp_path / "b.docx", BULLETIN_1108))
    lines = text.splitlines()
    assert lines[:3] == [
        "Twenty-third Sunday after Trinity",
        "November 8, 2026",
        "Old Testament ReadingProverbs 8:11\u201322",
    ]
    assert lines[3].startswith("11For wisdom is better than jewels,and all")


def test_extract_text_skips_other_formats_and_bad_files(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    doc = tmp_path / "bulletin.doc"
    doc.write_bytes(b"%PDF")
    assert extract_text(doc) is None
    assert "only .docx, .pdf, and .txt" in caplog.text
    broken = tmp_path / "broken.docx"
    broken.write_bytes(b"not a zip")
    assert extract_text(broken) is None
    empty = tmp_path / "empty.docx"
    with zipfile.ZipFile(empty, "w") as archive:
        archive.writestr("other.xml", "<x/>")
    assert extract_text(empty) is None
    notes = tmp_path / "notes.txt"
    notes.write_text("hello", encoding="utf-8")
    assert extract_text(notes) == "hello"
    assert is_supported("A.DOCX") and is_supported("a.PDF") and not is_supported("a.doc")


def test_pdf_pages_and_bulletin_parsing(tmp_path: Path) -> None:
    text = pdf_text(make_pdf(tmp_path / "bulletin.pdf", BULLETIN_PDF_PAGES))
    lines = text.splitlines()
    assert lines[:3] == [
        "Twenty-third Sunday after Trinity",
        "November 8, 2026",
        "Old Testament Reading Proverbs 8:11-22",
    ]
    assert "Holy Gospel Matthew 22:15-22" in lines
    header = parse_header(text)
    assert header is not None
    assert header.occasion == "Twenty-third Sunday after Trinity"
    assert header.service_date.isoformat() == "2026-11-08"
    readings = parse_readings(text)
    assert [(r.label, r.reference) for r in readings] == [
        ("Old Testament", "Proverbs 8:11-22"),
        ("Epistle", "Philippians 3:17-21"),
        ("Gospel", "Matthew 22:15-22"),
    ]


def test_pdf_extract_text_roundtrip(tmp_path: Path) -> None:
    path = make_pdf(tmp_path / "bulletin.pdf", BULLETIN_PDF_PAGES)
    assert extract_text(path) == pdf_text(path)


def test_pdf_corrupt_and_empty(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.pdf"
    corrupt.write_bytes(b"%PDF-1.4\ngarbage not a real pdf")
    with pytest.raises(ValueError, match=r"corrupt\.pdf"):
        pdf_text(corrupt)
    assert extract_text(corrupt) is None
    empty = tmp_path / "empty.pdf"
    empty.write_bytes(b"")
    with pytest.raises(ValueError):
        pdf_text(empty)
    assert extract_text(empty) is None


def test_pdf_size_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("georg.documents.MAX_PDF_BYTES", 100)
    path = make_pdf(tmp_path / "big.pdf", BULLETIN_PDF_PAGES)
    assert path.stat().st_size > 100
    with pytest.raises(ValueError, match="bytes"):
        pdf_text(path)
    assert extract_text(path) is None


def test_pdf_page_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("georg.documents.MAX_PDF_PAGES", 1)
    path = make_pdf(tmp_path / "many.pdf", BULLETIN_PDF_PAGES)
    with pytest.raises(ValueError, match="pages"):
        pdf_text(path)
