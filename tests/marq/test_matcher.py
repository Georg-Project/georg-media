# SPDX-License-Identifier: AGPL-3.0-only
"""Marq bulletin project date matching tests."""

from datetime import date

import pytest

from georg.marq.matcher import match_bulletin_project

SERVICE_DATE = date(2026, 1, 4)


@pytest.mark.parametrize(
    "title",
    [
        "Bulletin 2026-01-04",
        "Worship 01.04.26",
        "Worship 1.4.26",
        "Worship 1.04.26",
        "Worship 01.4.26",
        "Worship 01.04.2026",
        "Worship 1.4.2026",
        "Worship 01-04-26",
        "Worship 1-4-26",
        "Worship 1-04-26",
        "Worship 01-4-26",
        "Bulletin for January 4, 2026",
        "Jan 4 2026 bulletin",
        "Jan. 4 2026 bulletin",
    ],
)
def test_matches_common_church_date_formats(title: str) -> None:
    project = {"id": "p1", "title": title, "lastModified": "2026-01-01T00:00:00Z"}
    assert match_bulletin_project([project], SERVICE_DATE) is project


def test_no_date_match() -> None:
    projects = [{"id": "p1", "title": "Epiphany Bulletin"}]
    assert match_bulletin_project(projects, SERVICE_DATE) is None


def test_unpadded_date_does_not_match_inside_another_month() -> None:
    projects = [{"id": "p1", "title": "Worship 11.4.26"}]
    assert match_bulletin_project(projects, SERVICE_DATE) is None


def test_most_recently_modified_match_wins() -> None:
    older = {"id": "older", "title": "Bulletin 2026-01-04", "lastModified": "2026-01-01T00:00:00Z"}
    newer = {"id": "newer", "title": "Bulletin 01.04.26", "lastModified": "2026-01-03T00:00:00Z"}
    assert match_bulletin_project([older, newer], SERVICE_DATE) is newer


def test_title_is_only_a_tie_breaker() -> None:
    first = {
        "id": "first",
        "title": "January 4, 2026 Traditional Worship",
        "lastModified": "2026-01-03T00:00:00Z",
    }
    second = {
        "id": "second",
        "title": "January 4, 2026 Contemporary Worship",
        "lastModified": "2026-01-03T00:00:00Z",
    }
    assert match_bulletin_project([first, second], SERVICE_DATE, "Contemporary Worship") is second


def test_missing_modified_timestamp_does_not_win() -> None:
    undated = {"id": "undated", "title": "Bulletin 2026-01-04"}
    dated = {
        "id": "dated",
        "title": "Bulletin 2026-01-04",
        "lastModified": "2020-01-01T00:00:00Z",
    }
    assert match_bulletin_project([undated, dated], SERVICE_DATE) is dated
