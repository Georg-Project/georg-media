# SPDX-License-Identifier: AGPL-3.0-only
"""Occasion normalization, grouping, and liturgical ordering for the static archive.

Folding is deliberately conservative and deterministic: whitespace is normalized,
trailing parenthetical service modifiers are removed, recognized sub-parts of one
service fold to the service itself, and a recognized liturgical day followed by a
comma, semicolon, or spaced dash folds to that day.
The full original occasion remains display metadata; only browse grouping uses the
folded value returned here.
"""

import re

_WORD_NUMBER = {
    "first": 1,
    "second": 2,
    "third": 3,
    "fourth": 4,
    "fifth": 5,
    "sixth": 6,
    "seventh": 7,
    "eighth": 8,
    "ninth": 9,
    "tenth": 10,
    "eleventh": 11,
    "twelfth": 12,
    "thirteenth": 13,
    "fourteenth": 14,
    "fifteenth": 15,
    "sixteenth": 16,
    "seventeenth": 17,
    "eighteenth": 18,
    "nineteenth": 19,
    "twentieth": 20,
    "twenty-first": 21,
    "twenty-second": 22,
    "twenty-third": 23,
    "twenty-fourth": 24,
    "twenty-fifth": 25,
    "twenty-sixth": 26,
    "twenty-seventh": 27,
}

_TRAILING_MODIFIER = re.compile(r"\s+\([^()]*\)\s*$")
_COMBINED_DELIMITER = re.compile(r"\s*[,;]\s+|\s+[\u2013\u2014-]\s+")
_FUNERAL = re.compile(r"\bfuneral\b|\bmemorial service\b", re.IGNORECASE)
_SERVICE_TIME_MODIFIER = re.compile(
    r"^(?:early|late|morning|afternoon|evening|noon|midnight|night|"
    r"part\s+\d+|\d{1,2}(?::\d{2})?\s*(?:am|pm)(?:\s+service)?)$",
    re.IGNORECASE,
)


def normalize_occasion_text(raw: str) -> str:
    """Single-line whitespace-normalized occasion text."""
    return " ".join(raw.split())


def _key(text: str) -> str:
    normalized = normalize_occasion_text(text).lower().replace("\u2019", "'")
    normalized = normalized.replace("&", " and ")
    normalized = re.sub(r"[^a-z0-9]+", " ", normalized)
    return " ".join(normalized.split())


def _ordinal(text: str) -> int | None:
    lowered = text.lower()
    match = re.fullmatch(r"(\d+)(?:st|nd|rd|th)", lowered)
    if match:
        return int(match.group(1))
    key = lowered.replace(" ", "-")
    if key in _WORD_NUMBER:
        return _WORD_NUMBER[key]
    key = lowered.replace("-", " ")
    return _WORD_NUMBER.get(key)


def _ordinal_match(text: str, pattern: str) -> int | None:
    match = re.fullmatch(pattern, text, re.IGNORECASE)
    if not match:
        return None
    token = match.group(1)
    if token.isdigit():
        return int(token)
    return _ordinal(token)


def _static_church_year_position(key: str) -> int | None:
    positions = {
        "christmas eve": 100,
        "christmas day": 110,
        "the nativity of our lord": 110,
        "nativity of our lord": 110,
        "eve of the circumcision and name of jesus": 140,
        "eve of circumcision and name of jesus": 140,
        "new year s eve": 140,
        "new years eve": 140,
        "the circumcision and name of jesus": 150,
        "circumcision and name of jesus": 150,
        "circumcision of our lord": 150,
        "the epiphany of our lord": 200,
        "epiphany": 200,
        "epiphany of our lord": 200,
        "the baptism of our lord": 210,
        "baptism of our lord": 210,
        "the transfiguration of our lord": 300,
        "transfiguration of our lord": 300,
        "transfiguration": 300,
        "septuagesima": 340,
        "sexagesima": 350,
        "quinquagesima": 360,
        "ash wednesday": 400,
        "midweek lenten service": 545,
        "palm sunday": 550,
        "palm passion sunday": 550,
        "palm and passion sunday": 550,
        "sunday of the passion": 550,
        "monday of holy week": 552,
        "tuesday of holy week": 554,
        "wednesday of holy week": 556,
        "maundy thursday": 560,
        "holy thursday": 560,
        "good friday": 570,
        "holy saturday": 575,
        "the vigil of easter": 580,
        "vigil of easter": 580,
        "easter vigil": 580,
        "the resurrection of our lord": 600,
        "resurrection of our lord": 600,
        "easter day": 600,
        "easter sunday": 600,
        "the ascension of our lord": 665,
        "ascension of our lord": 665,
        "ascension day": 665,
        "sunday after the ascension": 670,
        "the day of pentecost": 700,
        "day of pentecost": 700,
        "pentecost": 700,
        "the holy trinity": 710,
        "holy trinity": 710,
        "trinity sunday": 710,
        "reformation day": 984,
        "the reformation": 984,
        "reformation": 984,
        "all saints day": 986,
        "all saints": 986,
        "thanksgiving eve": 1020,
        "thanksgiving day": 1025,
        "day of thanksgiving": 1025,
        "thanksgiving": 1025,
    }
    return positions.get(key)


def _church_year_position(text: str) -> int | None:
    key = _key(text)

    ordinal = _ordinal_match(
        text, r"(First|Second|Third|Fourth|1st|2nd|3rd|4th)\s+Sunday\s+(?:in|of)\s+Advent"
    )
    if ordinal is not None:
        return 10 + (ordinal - 1) * 20
    ordinal = _ordinal_match(
        text, r"(First|Second|Third|Fourth|1st|2nd|3rd|4th)\s+Week\s+of\s+Advent"
    )
    if ordinal is not None:
        return 20 + (ordinal - 1) * 20
    match = re.fullmatch(r"Advent\s+Midweek\s+([1-4])", text, re.IGNORECASE)
    if match:
        return 20 + (int(match.group(1)) - 1) * 20

    ordinal = _ordinal_match(text, r"(First|Second|1st|2nd)\s+Sunday\s+after\s+Christmas")
    if ordinal is not None:
        return 120 if ordinal == 1 else 160

    ordinal = _ordinal_match(
        text,
        r"(First|Second|Third|Fourth|Fifth|Sixth|Seventh|Eighth|1st|2nd|3rd|4th|5th|6th|7th|8th)\s+Sunday\s+after\s+(?:the\s+)?Epiphany",
    )
    if ordinal is not None:
        return 200 + ordinal * 10

    ordinal = _ordinal_match(
        text, r"(First|Second|Third|Fourth|Fifth|1st|2nd|3rd|4th|5th)\s+Sunday\s+in\s+Lent"
    )
    if ordinal is not None:
        return 400 + ordinal * 20
    match = re.fullmatch(r"Lent\s+Midweek\s+([1-5])", text, re.IGNORECASE)
    if match:
        return 410 + int(match.group(1)) * 20

    ordinal = _ordinal_match(
        text,
        r"(Second|Third|Fourth|Fifth|Sixth|Seventh|2nd|3rd|4th|5th|6th|7th)\s+Sunday\s+of\s+Easter",
    )
    if ordinal is not None:
        return 600 + ordinal * 10
    if key == "good shepherd sunday":
        return 640

    ordinal = _ordinal_match(
        text,
        r"(First|Second|Third|Fourth|Fifth|Sixth|Seventh|Eighth|Ninth|Tenth|Eleventh|Twelfth|Thirteenth|Fourteenth|Fifteenth|Sixteenth|Seventeenth|Eighteenth|Nineteenth|Twentieth|Twenty-first|Twenty-second|Twenty-third|Twenty-fourth|Twenty-fifth|Twenty-sixth|Twenty-seventh|\d+(?:st|nd|rd|th))\s+Sunday\s+after\s+Pentecost",
    )
    if ordinal is not None and ordinal <= 27:
        return 700 + (ordinal + 1) * 10
    ordinal = _ordinal_match(
        text,
        r"(First|Second|Third|Fourth|Fifth|Sixth|Seventh|Eighth|Ninth|Tenth|Eleventh|Twelfth|Thirteenth|Fourteenth|Fifteenth|Sixteenth|Seventeenth|Eighteenth|Nineteenth|Twentieth|Twenty-first|Twenty-second|Twenty-third|Twenty-fourth|Twenty-fifth|Twenty-sixth|Twenty-seventh|\d+(?:st|nd|rd|th))\s+Sunday\s+after\s+Trinity",
    )
    if ordinal is not None and ordinal <= 27:
        return 700 + (ordinal + 1) * 10

    compact = key.replace(" ", "")
    if compact in {"thirdlastsundayofthechurchyear", "thirdlastsundayaftertrinity"}:
        return 990
    if compact in {"secondlastsundayofthechurchyear", "secondlastsundayaftertrinity"}:
        return 1000
    if compact in {"lastsundayofthechurchyear", "lastsundayaftertrinity"}:
        return 1010

    return _static_church_year_position(key)


def _is_church_year_occasion(text: str) -> bool:
    return _church_year_position(text) is not None


def _normalize_single_group(text: str) -> str:
    if re.fullmatch(r"Good\s+Friday\s+Tenebrae", text, re.IGNORECASE):
        return "Good Friday"
    if re.fullmatch(r"Good\s+Friday\s+Tre\s+Ore(?:\s+[1-7])?", text, re.IGNORECASE):
        return "Good Friday"
    if re.fullmatch(
        r"Midweek\s+Lenten\s+Service\s*[-\u2013\u2014:]\s*(?:Evening|Morning|Afternoon)",
        text,
        re.IGNORECASE,
    ):
        return "Midweek Lenten Service"
    if _key(text) == "trinity sunday":
        return "The Holy Trinity"
    return text


def occasion_browse_groups(raw: str) -> tuple[str, ...]:
    """Browse-group labels for one raw occasion (two for combined Church Year + special)."""
    text = normalize_occasion_text(raw)
    if not text:
        return ()
    while True:
        folded = _TRAILING_MODIFIER.sub("", text).strip()
        if folded == text or not folded:
            break
        text = folded

    normalized = _normalize_single_group(text)
    if normalized != text:
        return (normalized,)

    combined = _COMBINED_DELIMITER.split(text, maxsplit=1)
    if len(combined) == 2:
        primary = _normalize_single_group(combined[0].strip())
        if _is_church_year_occasion(primary):
            secondary = _normalize_single_group(combined[1].strip())
            if (
                secondary
                and _key(secondary) != _key(primary)
                and not _SERVICE_TIME_MODIFIER.fullmatch(secondary)
            ):
                return (primary, secondary)
            return (primary,)

    return (normalized,)


def canonical_occasion_group(raw: str) -> str:
    """The primary folded browse-group label for one raw occasion or legacy series value."""
    groups = occasion_browse_groups(raw)
    return groups[0] if groups else ""


_FEAST_ORDER: tuple[tuple[int, tuple[str, ...]], ...] = (
    (10, ("st andrew", "st andrew apostle", "saint andrew", "saint andrew apostle")),
    (15, ("st thomas", "saint thomas", "st thomas apostle")),
    (
        20,
        (
            "st stephen",
            "st stephen martyr",
            "st stephen deacon and martyr",
            "saint stephen",
            "the feast of stephen",
        ),
    ),
    (
        25,
        (
            "st john",
            "saint john",
            "st john apostle and evangelist",
            "saint john apostle and evangelist",
        ),
    ),
    (
        30,
        (
            "holy innocents",
            "the holy innocents",
            "holy innocents martyrs",
            "the holy innocents martyrs",
        ),
    ),
    (40, ("the confession of st peter", "confession of st peter", "confession of saint peter")),
    (50, ("st timothy", "saint timothy", "st timothy pastor and confessor")),
    (60, ("the conversion of st paul", "conversion of st paul", "conversion of saint paul")),
    (70, ("st titus", "saint titus", "st titus pastor and confessor")),
    (
        80,
        (
            "the purification of mary and the presentation of our lord",
            "purification of mary and the presentation of our lord",
            "the purification and presentation of our lord",
            "purification and presentation",
            "the presentation of our lord",
            "presentation of our lord",
            "candlemas",
        ),
    ),
    (90, ("st matthias", "saint matthias", "st matthias apostle")),
    (
        95,
        (
            "st joseph",
            "saint joseph",
            "st joseph guardian of jesus",
            "saint joseph guardian of jesus",
        ),
    ),
    (100, ("the annunciation of our lord", "annunciation of our lord", "annunciation")),
    (110, ("st mark", "saint mark", "st mark evangelist")),
    (
        120,
        (
            "st philip and st james",
            "saint philip and saint james",
            "sts philip and james",
            "st philip and st james apostles",
        ),
    ),
    (130, ("the visitation", "visitation")),
    (140, ("st barnabas", "saint barnabas", "st barnabas apostle")),
    (
        150,
        (
            "the nativity of st john the baptist",
            "nativity of st john the baptist",
            "nativity of saint john the baptist",
        ),
    ),
    (
        160,
        (
            "the presentation of the augsburg confession",
            "presentation of the augsburg confession",
        ),
    ),
    (
        170,
        (
            "st peter and st paul",
            "saint peter and saint paul",
            "sts peter and paul",
            "st peter and st paul apostles",
        ),
    ),
    (180, ("st mary magdalene", "saint mary magdalene")),
    (
        190,
        (
            "st james the elder",
            "saint james the elder",
            "st james the elder apostle",
        ),
    ),
    (
        200,
        ("st mary mother of our lord", "saint mary mother of our lord", "st mary mother of god"),
    ),
    (210, ("st bartholomew", "saint bartholomew", "st bartholomew apostle")),
    (
        220,
        (
            "the martyrdom of st john the baptist",
            "martyrdom of st john the baptist",
            "martyrdom of saint john the baptist",
        ),
    ),
    (230, ("holy cross day", "holy cross")),
    (240, ("st matthew", "saint matthew", "st matthew apostle and evangelist")),
    (
        250,
        (
            "st michael and all angels",
            "saint michael and all angels",
            "michaelmas",
        ),
    ),
    (260, ("st luke", "saint luke", "st luke evangelist")),
    (
        270,
        (
            "st james of jerusalem",
            "saint james of jerusalem",
            "st james of jerusalem brother of jesus and martyr",
            "saint james of jerusalem brother of jesus and martyr",
        ),
    ),
    (
        280,
        (
            "st simon and st jude",
            "saint simon and saint jude",
            "sts simon and jude",
            "st simon and st jude apostles",
        ),
    ),
)


def _feast_position(text: str) -> int | None:
    key = _key(text)
    for position, aliases in _FEAST_ORDER:
        if key in {_key(alias) for alias in aliases}:
            return position
    if key.startswith(("st ", "saint ")) or re.search(r"\b(?:feast|commemoration)\b", key):
        return 900
    return None


def occasion_section(text: str) -> int:
    """Browse section: 1 Church Year, 2 feasts, 3 special services."""
    if _FUNERAL.search(text):
        return 3
    if _church_year_position(text) is not None:
        return 1
    if _feast_position(text) is not None:
        return 2
    return 3


def occasion_sort_key(text: str) -> tuple[int, int, str, str]:
    """Deterministic liturgical/calendar/alphabetical key for a folded occasion label."""
    canonical = canonical_occasion_group(text)
    section = occasion_section(canonical)
    alpha = canonical.casefold()
    if section == 1:
        return (1, _church_year_position(canonical) or 0, alpha, canonical)
    if section == 2:
        return (2, _feast_position(canonical) or 900, alpha, canonical)
    return (3, 0, alpha, canonical)


SECTION_HEADINGS = {
    1: "Church Year",
    2: "Feasts, Festivals & Commemorations",
    3: "Special Services",
}


def sectioned_occasion_keys(
    keys: tuple[str, ...], labels: dict[str, str]
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Ordered `(heading, keys)` groups, with one flat unheaded group as fallback."""
    ordered = sorted(
        (key for key in keys if key in labels),
        key=lambda key: (*occasion_sort_key(labels[key]), key),
    )
    sections: dict[int, list[str]] = {1: [], 2: [], 3: []}
    for key in ordered:
        sections[occasion_section(labels[key])].append(key)
    nonempty = [
        (section, section_keys) for section, section_keys in sections.items() if section_keys
    ]
    if len(nonempty) <= 1:
        return (("", tuple(ordered)),)
    return tuple(
        (SECTION_HEADINGS[section], tuple(section_keys)) for section, section_keys in nonempty
    )
