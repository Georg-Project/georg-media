# SPDX-License-Identifier: AGPL-3.0-only
"""Tiny valid .pdf files for tests: each page is a list of text lines.

The PDF is assembled by hand with correct cross-reference offsets, using only the
base-14 Helvetica font, so no binary fixture or extra library is needed.
"""

from collections.abc import Sequence
from pathlib import Path

BULLETIN_PDF_PAGES: list[list[str]] = [
    [
        "Twenty-third Sunday after Trinity",
        "November 8, 2026",
        "Old Testament Reading Proverbs 8:11-22",
        "11 For wisdom is better than jewels, and all that you may desire cannot compare.",
        "Epistle Philippians 3:17-21",
        "17 Brothers, join in imitating me, and keep your eyes on those who walk.",
    ],
    [
        "Holy Gospel Matthew 22:15-22",
        "15 Then the Pharisees went and plotted how to entangle him in his words.",
    ],
]


def pdf_bytes(pages: Sequence[Sequence[str]]) -> bytes:
    objects: list[bytes] = []
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(len(pages)))
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode())
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for lines in pages:
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {len(objects) + 2} 0 R >>".encode()
        )
        parts = []
        for j, line in enumerate(lines):
            esc = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            parts.append(f"({esc}) Tj" if j == 0 else f"T* ({esc}) Tj")
        stream = ("BT /F1 12 Tf 72 750 Td 14 TL " + " ".join(parts) + " ET").encode()
        objects.append(
            b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream"
        )
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref_pos = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n"
    ).encode()
    return bytes(out)


def make_pdf(path: Path, pages: Sequence[Sequence[str]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(pdf_bytes(pages))
    return path
