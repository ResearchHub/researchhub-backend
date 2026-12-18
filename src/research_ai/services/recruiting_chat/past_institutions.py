"""Where a person worked before, with years, from their OpenAlex author record.

OpenAlex's ``affiliations`` lists every institution any of the person's
papers names for them, with the years of those papers. Most entries are not
places the person worked: over half name an institution in a single year (a
co-author's, a misattributed paper), a university is listed beside its
hospital or campus, and the years of one institution can lie decades apart.
``past_institutions`` keeps the few that look like positions:

- The years of an institution are split into runs at gaps of more than
  ``MAX_GAP_YEARS``; its longest run (the later on a tie) counts if it has
  papers in at least ``MIN_YEARS`` different years. Its first and last year
  are the institution's.
- A current institution is not a past one, nor is an organisation that
  contains it, whatever the record says.
- An organisation that contains another kept institution is left out when
  that one covers all of its years.
- At most ``MAX_PAST_INSTITUTIONS`` are kept, those with the most years of
  papers, latest first.

The years are those of papers, so they can run past the time someone left a
place and begin after they arrived: they are not dates of employment.
"""

from utils.openalex import normalize_openalex_id

MIN_YEARS = 3
MAX_GAP_YEARS = 2
MAX_PAST_INSTITUTIONS = 5
_MAX_NAME_CHARS = 255


def _id(value: object) -> str:
    return normalize_openalex_id(str(value or "")).upper()


def _lineage(institution: dict) -> set[str]:
    """The ids of the organisations that contain ``institution``."""
    parents = {_id(item) for item in institution.get("lineage") or [] if item}
    return parents - {_id(institution.get("id"))}


def _longest_run(years: object) -> list[int]:
    """The longest run of ``years`` without a gap of more than
    ``MAX_GAP_YEARS``, the later of two equally long ones."""
    valid = sorted(
        {
            year
            for year in (years if isinstance(years, list) else [])
            if isinstance(year, int) and not isinstance(year, bool)
        }
    )
    best: list[int] = []
    run: list[int] = []
    for year in valid:
        if run and year - run[-1] > MAX_GAP_YEARS:
            run = []
        run.append(year)
        if len(run) >= len(best):
            best = list(run)
    return best


def past_institutions(author: object) -> list[dict]:
    """The past institutions in an OpenAlex author record, latest first, each
    ``{"id", "name", "first_year", "last_year"}``; empty without any."""
    author = author if isinstance(author, dict) else {}
    current = [
        institution
        for institution in author.get("last_known_institutions") or []
        if isinstance(institution, dict)
    ]
    skip = {_id(institution.get("id")) for institution in current}
    for institution in current:
        skip |= _lineage(institution)
    rows = []
    for item in author.get("affiliations") or []:
        institution = item.get("institution") if isinstance(item, dict) else None
        if not isinstance(institution, dict):
            continue
        bare, name = _id(institution.get("id")), institution.get("display_name")
        run = _longest_run(item.get("years"))
        if not bare or bare in skip or not isinstance(name, str) or not name.strip():
            continue
        if len(run) >= MIN_YEARS:
            rows.append(
                {
                    "id": bare,
                    "name": " ".join(name.split())[:_MAX_NAME_CHARS],
                    "run": run,
                    "lineage": _lineage(institution),
                }
            )
    rows = [row for row in rows if not _covered(row, rows)]
    rows.sort(key=lambda row: (-len(row["run"]), -row["run"][-1], row["id"]))
    rows = rows[:MAX_PAST_INSTITUTIONS]
    rows.sort(key=lambda row: (-row["run"][-1], -row["run"][0], row["id"]))
    return [
        {
            "id": row["id"],
            "name": row["name"],
            "first_year": row["run"][0],
            "last_year": row["run"][-1],
        }
        for row in rows
    ]


def _covered(row: dict, rows: list[dict]) -> bool:
    """Whether the institutions ``row`` contains cover all of its years."""
    covered = {
        year for other in rows if row["id"] in other["lineage"] for year in other["run"]
    }
    return covered.issuperset(row["run"])
