# SPDX-License-Identifier: AGPL-3.0-only
"""Match a church service date to the corresponding Marq bulletin project."""

import re
from datetime import UTC, date, datetime
from typing import Any

_MODIFIED_KEYS = ("lastModified", "last_modified", "modifiedAt", "modified_at", "updatedAt")
_WORDS = re.compile(r"[a-z0-9]+")
_IGNORED_TITLE_WORDS = {"service", "worship", "bulletin", "sunday", "the", "and", "of"}
_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


def _project_title(project: dict[str, Any]) -> str:
    for key in ("title", "name"):
        value = project.get(key)
        if isinstance(value, str):
            return value
    return ""


def _modified(project: dict[str, Any]) -> datetime:
    for key in _MODIFIED_KEYS:
        value = project.get(key)
        if not isinstance(value, str) or not value:
            continue
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            continue
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return datetime.min.replace(tzinfo=UTC)


def date_strings(service_date: date) -> set[str]:
    """Common church-bulletin renderings of `service_date`."""
    full_month = _MONTHS[service_date.month - 1]
    short_month = full_month[:3]
    mm = f"{service_date.month:02d}"
    dd = f"{service_date.day:02d}"
    m = str(service_date.month)
    d = str(service_date.day)
    yy = service_date.strftime("%y")
    yyyy = service_date.strftime("%Y")
    return {
        service_date.isoformat(),
        f"{mm}.{dd}.{yy}",
        f"{m}.{d}.{yy}",
        f"{mm}.{dd}.{yyyy}",
        f"{m}.{d}.{yyyy}",
        f"{mm}-{dd}-{yy}",
        f"{m}-{d}-{yy}",
        f"{mm}-{dd}-{yyyy}",
        f"{m}-{d}-{yyyy}",
        f"{full_month} {service_date.day}, {yyyy}",
        f"{short_month} {service_date.day} {yyyy}",
        f"{short_month}. {service_date.day} {yyyy}",
    }


def _title_words(title: str | None) -> set[str]:
    if not title:
        return set()
    return {
        word
        for word in _WORDS.findall(title.lower())
        if len(word) > 2 and word not in _IGNORED_TITLE_WORDS
    }


def _contains_date(title: str, needle: str) -> bool:
    """Whether `needle` appears as a whole date token, not inside another date."""
    for match in re.finditer(re.escape(needle), title):
        before = title[match.start() - 1] if match.start() else ""
        after = title[match.end()] if match.end() < len(title) else ""
        if not before.isalnum() and not after.isalnum():
            return True
    return False


def match_bulletin_project(
    projects: list[dict[str, Any]], service_date: date, title: str | None = None
) -> dict[str, Any] | None:
    """Return the project whose name contains the service date.

    Several projects can contain the same date (drafts, copies, or weekly
    versions). The most recently modified one wins. `title` is only a final
    tie-breaker and never substitutes for a date match.
    """
    needles = {text.lower() for text in date_strings(service_date)}
    matches = [
        project
        for project in projects
        if any(_contains_date(_project_title(project).lower(), needle) for needle in needles)
    ]
    if not matches:
        return None

    wanted = _title_words(title)

    def key(project: dict[str, Any]) -> tuple[datetime, int, str]:
        words = _title_words(_project_title(project))
        shared = len(words & wanted)
        return (_modified(project), shared, _project_title(project).lower())

    return max(matches, key=key)
