"""A public ORCID record, reduced to what a chat agent drafting for its owner needs.

ORCID's ``/record`` JSON nests every value several levels deep and repeats
source metadata on each item; this keeps the facts: biography, keywords,
links, affiliations (employment, education, distinctions and the like),
funding and works.
"""

_MAX_BIOGRAPHY_CHARS = 4000
_MAX_ITEMS = 50
MAX_WORKS = 100

# ORCID's affiliation sections, each a list of ``<kind>-summary`` items.
_AFFILIATIONS = (
    ("employments", "employment", "employment"),
    ("educations", "education", "education"),
    ("qualifications", "qualification", "qualifications"),
    ("distinctions", "distinction", "distinctions"),
    ("invited-positions", "invited-position", "invited_positions"),
    ("memberships", "membership", "memberships"),
    ("services", "service", "services"),
)


def summarize_orcid_record(record: dict) -> dict:
    """The record's facts; empty sections are left out."""
    person = _get(record, "person") or {}
    activities = _get(record, "activities-summary") or {}
    summary = {
        "orcid": _get(record, "orcid-identifier", "uri"),
        "name": _name(person),
        "biography": (_get(person, "biography", "content") or "").strip()[
            :_MAX_BIOGRAPHY_CHARS
        ]
        or None,
        "keywords": [
            keyword["content"]
            for keyword in _list(person, "keywords", "keyword")
            if keyword.get("content")
        ][:_MAX_ITEMS],
        "links": [
            {"name": item.get("url-name"), "url": _get(item, "url", "value")}
            for item in _list(person, "researcher-urls", "researcher-url")
            if _get(item, "url", "value")
        ][:_MAX_ITEMS],
    }
    for section, kind, key in _AFFILIATIONS:
        summary[key] = [
            _affiliation(item[f"{kind}-summary"])
            for group in _list(activities, section, "affiliation-group")
            for item in group.get("summaries") or []
            if item.get(f"{kind}-summary")
        ][:_MAX_ITEMS]
    summary["funding"] = [
        _funding(group["funding-summary"][0])
        for group in _list(activities, "fundings", "group")
        if group.get("funding-summary")
    ][:_MAX_ITEMS]
    works = [
        _work(group)
        for group in _list(activities, "works", "group")
        if group.get("work-summary")
    ]
    summary["works"] = works[:MAX_WORKS]
    if len(works) > MAX_WORKS:
        summary["works_total"] = len(works)
    return {key: value for key, value in summary.items() if value}


def _name(person: dict) -> str | None:
    parts = (
        _get(person, "name", "given-names", "value"),
        _get(person, "name", "family-name", "value"),
    )
    return " ".join(part.strip() for part in parts if part and part.strip()) or None


def _affiliation(item: dict) -> dict:
    return _compact(
        {
            "organization": _get(item, "organization", "name"),
            "department": item.get("department-name"),
            "role": item.get("role-title"),
            "start": _date(item.get("start-date")),
            "end": _date(item.get("end-date")),
        }
    )


def _funding(item: dict) -> dict:
    grant_numbers = [
        identifier.get("external-id-value")
        for identifier in _list(item, "external-ids", "external-id")
        if identifier.get("external-id-type") == "grant_number"
    ]
    return _compact(
        {
            "title": _get(item, "title", "title", "value"),
            "type": item.get("type"),
            "funder": _get(item, "organization", "name"),
            "grant_number": grant_numbers[0] if grant_numbers else None,
            "start": _date(item.get("start-date")),
            "end": _date(item.get("end-date")),
        }
    )


def _work(group: dict) -> dict:
    # ORCID lists the owner's preferred source of a work first.
    item = group["work-summary"][0]
    dois = [
        identifier.get("external-id-value")
        for identifier in _list(group, "external-ids", "external-id")
        if identifier.get("external-id-type") == "doi"
    ]
    year = _get(item, "publication-date", "year", "value")
    return _compact(
        {
            "title": _get(item, "title", "title", "value"),
            "type": item.get("type"),
            "year": int(year) if year and year.isdigit() else None,
            "journal": _get(item, "journal-title", "value"),
            "doi": dois[0] if dois else None,
        }
    )


def _date(value) -> str | None:
    """``YYYY`` or ``YYYY-MM`` from ORCID's ``{"year": {"value": ...}}`` dates."""
    year = _get(value, "year", "value")
    if not year:
        return None
    month = _get(value, "month", "value")
    return f"{year}-{month}" if month else year


def _get(value, *keys):
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _list(value, *keys) -> list[dict]:
    items = _get(value, *keys)
    return [item for item in items if isinstance(item, dict)] if items else []


def _compact(values: dict) -> dict:
    return {key: value for key, value in values.items() if value is not None}
