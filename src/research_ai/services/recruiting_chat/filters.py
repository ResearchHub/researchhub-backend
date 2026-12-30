"""The five recruiting filters: what they hold, and who passes them.

A recruiting search keeps one set of filters (``RecruitingList.filters``).
They are rules on the search, strict and enforced by the server:

- ``countries``, ``sectors`` and the institution lists test the person's
  current position, OpenAlex's ``last_known_institutions``; a person passes
  when any current institution matches, and fails ``institutions_exclude``
  when any current institution is in an excluded organisation (subsidiaries
  included, through OpenAlex ``lineage``).
- ``published_within_years`` and ``experience`` read the author record's
  ``counts_by_year`` (see ``person_values``).
- A person with no value for a set filter fails it.

``SearchFilters`` is the validated value; ``FilterCheck`` applies it for a
given year, both to people ``find_people`` looks up (it is the search's
``PeopleFilter``) and to the values stored on candidates and list rows.
"""

import dataclasses
import re
from dataclasses import dataclass, field

from django.utils import timezone

from research_ai.services.recruiting_chat.countries import (
    COUNTRIES,
    country_name,
    expand_region,
)
from utils.openalex import normalize_openalex_id

COUNTRIES_KEY = "countries"
SECTORS_KEY = "sectors"
INCLUDE_KEY = "institutions_include"
EXCLUDE_KEY = "institutions_exclude"
PUBLISHED_KEY = "published_within_years"
EXPERIENCE_KEY = "experience"
FILTER_KEYS = (
    COUNTRIES_KEY,
    SECTORS_KEY,
    INCLUDE_KEY,
    EXCLUDE_KEY,
    PUBLISHED_KEY,
    EXPERIENCE_KEY,
)
# The filters OpenAlex can test on an author's current institutions.
INSTITUTION_KEYS = (COUNTRIES_KEY, SECTORS_KEY, INCLUDE_KEY, EXCLUDE_KEY)

ACADEMIA = "academia"
INDUSTRY = "industry"
OTHER = "other"
SECTORS = (ACADEMIA, INDUSTRY, OTHER)
# OpenAlex institution types per sector (as sciterm maps them).
SECTOR_TYPES = {
    INDUSTRY: ("company",),
    ACADEMIA: ("education", "healthcare", "facility", "government", "nonprofit"),
    OTHER: ("archive", "funder", "other"),
}
PUBLISHED_WITHIN = (1, 2, 3, 5)
EXPERIENCE_RANGES = {
    "0-5": (0, 5),
    "6-10": (6, 10),
    "11-15": (11, 15),
    "16+": (16, None),
}
MAX_INSTITUTIONS = 20
# Earlier papers this far before the next are strays, not the career's start,
# when they fall in at most STRAY_MAX_YEARS distinct years.
STRAY_GAP_YEARS = 10
STRAY_MAX_YEARS = 2
_MAX_NAME_CHARS = 255
_INSTITUTION_ID = re.compile(r"^I\d+$")


def sector_of(institution_type: object) -> str | None:
    """The sector of an OpenAlex institution type; ``None`` when unknown."""
    if not isinstance(institution_type, str) or not institution_type:
        return None
    for sector, types in SECTOR_TYPES.items():
        if institution_type in types:
            return sector
    return OTHER


class FiltersError(ValueError):
    """Filters that do not validate; ``errors`` is keyed by field."""

    def __init__(self, errors: dict[str, list[str]]):
        super().__init__("invalid filters")
        self.errors = errors


@dataclass(frozen=True)
class SearchFilters:
    """One search's filters. Institutions are ``(id, name)`` pairs."""

    countries: tuple[str, ...] = ()
    sectors: tuple[str, ...] = ()
    institutions_include: tuple[tuple[str, str], ...] = ()
    institutions_exclude: tuple[tuple[str, str], ...] = ()
    published_within_years: int | None = None
    experience: tuple[str, ...] = ()

    @classmethod
    def from_stored(cls, data: object) -> SearchFilters:
        """The filters saved on a list; anything unreadable counts as unset."""
        try:
            return validate_filters(data if isinstance(data, dict) else {})
        except FiltersError:
            return cls()

    def as_dict(self) -> dict:
        return {
            COUNTRIES_KEY: list(self.countries),
            SECTORS_KEY: list(self.sectors),
            INCLUDE_KEY: [{"id": i, "name": n} for i, n in self.institutions_include],
            EXCLUDE_KEY: [{"id": i, "name": n} for i, n in self.institutions_exclude],
            PUBLISHED_KEY: self.published_within_years,
            EXPERIENCE_KEY: list(self.experience),
        }

    def is_set(self, key: str) -> bool:
        value = getattr(self, key)
        return value is not None and value != ()

    @property
    def active_keys(self) -> list[str]:
        return [key for key in FILTER_KEYS if self.is_set(key)]

    @property
    def is_empty(self) -> bool:
        return not self.active_keys

    def replace(self, **values) -> SearchFilters:
        """A copy with ``values`` in place of the given fields."""
        fields = {f.name: getattr(self, f.name) for f in dataclasses.fields(self)}
        return SearchFilters(**{**fields, **values})

    def rules(self) -> dict:
        """The filters without what does not change who passes: the order
        values were given in, and the institutions' names."""
        return {
            COUNTRIES_KEY: sorted(self.countries),
            SECTORS_KEY: sorted(self.sectors),
            INCLUDE_KEY: sorted(i for i, _n in self.institutions_include),
            EXCLUDE_KEY: sorted(i for i, _n in self.institutions_exclude),
            PUBLISHED_KEY: self.published_within_years,
            EXPERIENCE_KEY: sorted(self.experience),
        }

    def narrows(self, other: SearchFilters) -> bool:
        """Whether everyone who passes these filters passes ``other`` too, as
        their values alone can tell; equal filters do."""
        mine, theirs = self.rules(), other.rules()
        for key in (COUNTRIES_KEY, SECTORS_KEY, INCLUDE_KEY, EXPERIENCE_KEY):
            # An empty choice lets everyone pass.
            if theirs[key] and not (mine[key] and set(mine[key]) <= set(theirs[key])):
                return False
        if not set(theirs[EXCLUDE_KEY]) <= set(mine[EXCLUDE_KEY]):
            return False
        years, limit = mine[PUBLISHED_KEY], theirs[PUBLISHED_KEY]
        return limit is None or (years is not None and years <= limit)


# -- validation -------------------------------------------------------------


def _strings(value, key, errors) -> list[str] | None:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        errors[key] = ["Must be a list of strings."]
        return None
    return value


def _countries(value, errors, *, regions: bool) -> tuple[str, ...]:
    items = _strings(value, COUNTRIES_KEY, errors)
    if items is None:
        return ()
    codes: list[str] = []
    unknown = []
    for item in items:
        expanded = expand_region(item) if regions else None
        code = item.strip().upper() if regions else item
        if expanded is not None:
            codes.extend(expanded)
        elif code in COUNTRIES:
            codes.append(code)
        else:
            unknown.append(item)
    if unknown:
        errors[COUNTRIES_KEY] = [
            f"Not an ISO 3166-1 alpha-2 country code: {', '.join(unknown[:5])}."
        ]
    return tuple(dict.fromkeys(codes))


def _choices(value, key, allowed, errors) -> tuple[str, ...]:
    items = _strings(value, key, errors)
    if items is None:
        return ()
    unknown = [item for item in items if item not in allowed]
    if unknown:
        errors[key] = [f"Unknown value: {', '.join(unknown[:5])}."]
        return ()
    # In the order the choices are listed, so equal sets compare equal.
    return tuple(choice for choice in allowed if choice in items)


def _institutions(value, key, errors) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, list):
        errors[key] = ["Must be a list of {id, name}."]
        return ()
    if len(value) > MAX_INSTITUTIONS:
        errors[key] = [f"At most {MAX_INSTITUTIONS} institutions."]
        return ()
    institutions: dict[str, str] = {}
    for item in value:
        if not isinstance(item, dict) or set(item) - {"id", "name"}:
            errors[key] = ["Each institution must be {id, name}."]
            return ()
        bare = normalize_openalex_id(str(item.get("id") or "")).upper()
        name = item.get("name")
        if not _INSTITUTION_ID.match(bare):
            errors[key] = [f"Not an OpenAlex institution id: {item.get('id')!r}."]
            return ()
        if not isinstance(name, str) or not name.strip():
            errors[key] = ["Each institution needs a name."]
            return ()
        institutions.setdefault(bare, " ".join(name.split())[:_MAX_NAME_CHARS])
    return tuple(institutions.items())


def _published(value, errors) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or value not in PUBLISHED_WITHIN:
        errors[PUBLISHED_KEY] = [
            f"Must be one of {', '.join(map(str, PUBLISHED_WITHIN))}, or null."
        ]
        return None
    return int(value)


def validate_filters(
    data: object, *, partial: bool = False, regions: bool = False
) -> SearchFilters | dict:
    """Validated filters from a request body; raises ``FiltersError``.

    A key left out means no filter for it. With ``partial`` the result is a
    dict of only the keys given, validated, for merging into saved filters.
    ``regions`` lets ``countries`` name region shortcuts (the agent's tool);
    the API takes upper-case codes only.
    """
    if not isinstance(data, dict):
        raise FiltersError({"non_field_errors": ["Filters must be an object."]})
    errors: dict[str, list[str]] = {}
    for key in data:
        if key not in FILTER_KEYS:
            errors[str(key)] = ["Unknown filter."]
    values = {}
    if COUNTRIES_KEY in data:
        values[COUNTRIES_KEY] = _countries(data[COUNTRIES_KEY], errors, regions=regions)
    if SECTORS_KEY in data:
        values[SECTORS_KEY] = _choices(data[SECTORS_KEY], SECTORS_KEY, SECTORS, errors)
    for key in (INCLUDE_KEY, EXCLUDE_KEY):
        if key in data:
            values[key] = _institutions(data[key], key, errors)
    if PUBLISHED_KEY in data:
        values[PUBLISHED_KEY] = _published(data[PUBLISHED_KEY], errors)
    if EXPERIENCE_KEY in data:
        values[EXPERIENCE_KEY] = _choices(
            data[EXPERIENCE_KEY], EXPERIENCE_KEY, tuple(EXPERIENCE_RANGES), errors
        )
    if errors:
        raise FiltersError(errors)
    return values if partial else SearchFilters(**values)


# -- per-person values ------------------------------------------------------


def first_paper_year(years: list[int]) -> int | None:
    """The first year of a career from the years with any paper.

    Papers before a gap of ``STRAY_GAP_YEARS`` or more (the difference
    between the two years) are strays (a school paper, a misattributed
    record) and are skipped, but only when they fall in at most
    ``STRAY_MAX_YEARS`` distinct years. More than that is a real early
    career with a pause, and it keeps the earlier start: reading a senior
    person as junior is the error to avoid.
    """
    years = sorted(set(years))
    if not years:
        return None
    start = 0
    for index in range(1, len(years)):
        gap = years[index] - years[index - 1]
        if gap >= STRAY_GAP_YEARS and index - start <= STRAY_MAX_YEARS:
            start = index
    return years[start]


def _institution(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    bare = normalize_openalex_id(str(raw.get("id") or "")).upper()
    if not bare:
        return None
    lineage = [
        normalize_openalex_id(str(item)).upper()
        for item in raw.get("lineage") or []
        if item
    ]
    country = raw.get("country_code")
    name = raw.get("display_name")
    return {
        "id": bare,
        "name": " ".join(name.split())[:_MAX_NAME_CHARS]
        if isinstance(name, str)
        else None,
        "type": raw.get("type") if isinstance(raw.get("type"), str) else None,
        "country": country.upper() if isinstance(country, str) else None,
        "lineage": sorted({bare, *lineage}),
    }


def person_values(author: object) -> dict:
    """What the filters read about one person, from their OpenAlex author record.

    ``current_institutions`` are the last known ones, each with its id, name,
    type, country and lineage (rows stored before names were kept have no
    ``name``). ``sector`` is the first one's. The paper years come
    from ``counts_by_year``: ``last_paper_year`` is the latest year with any
    work, ``first_paper_year`` the career's start (``first_paper_year``).
    Values OpenAlex does not give are ``None`` (or an empty list).
    """
    author = author if isinstance(author, dict) else {}
    institutions = [
        institution
        for institution in map(
            _institution, author.get("last_known_institutions") or []
        )
        if institution is not None
    ]
    years = []
    for row in author.get("counts_by_year") or []:
        if not isinstance(row, dict):
            continue
        year, count = row.get("year"), row.get("works_count")
        if (
            isinstance(year, int)
            and isinstance(count, int)
            and not isinstance(count, bool)
            and count > 0
        ):
            years.append(year)
    return {
        "current_institutions": institutions,
        "sector": sector_of(institutions[0]["type"]) if institutions else None,
        "first_paper_year": first_paper_year(years),
        "last_paper_year": max(years) if years else None,
    }


def shown_sector(values: dict, filters: SearchFilters | None = None) -> str | None:
    """The sector to show for a person: with a sector filter set, the first
    current institution's sector that passes it, so the shown sector never
    contradicts the filter; otherwise the first institution's."""
    if filters is not None and filters.sectors:
        for institution in values.get("current_institutions") or []:
            sector = sector_of((institution or {}).get("type"))
            if sector in filters.sectors:
                return sector
    return values.get("sector") or None


def _matches_institution_filters(institution: dict, filters: SearchFilters) -> bool:
    """Whether one current institution satisfies every institution-level
    filter in force (countries, sectors, only at, not from) by itself."""
    lineage = set(institution.get("lineage") or ())
    if filters.countries and institution.get("country") not in filters.countries:
        return False
    if filters.sectors and sector_of(institution.get("type")) not in filters.sectors:
        return False
    include = {i for i, _n in filters.institutions_include}
    if include and not lineage & include:
        return False
    exclude = {i for i, _n in filters.institutions_exclude}
    return not (exclude and lineage & exclude)


def shown_position(
    values: dict,
    filters: SearchFilters | None,
    *,
    institution: str,
    country: str,
) -> dict:
    """The ``institution``, ``country`` and ``sector`` to show for a person.

    With an institution-level filter in force, all three are those of one
    and the same current institution: the first that satisfies every such
    filter, so a row never reads as failing the filter it passed. A matching
    institution stored without a name (rows from before names were kept)
    falls back to the stored ``institution`` and ``country``. With no such
    filter, or no matching institution, the stored values stand.
    """
    shown = {
        "institution": institution,
        "country": country,
        "sector": shown_sector(values, filters),
    }
    if filters is None or not any(filters.is_set(k) for k in INSTITUTION_KEYS):
        return shown
    for current in values.get("current_institutions") or []:
        if not isinstance(current, dict):
            continue
        if not _matches_institution_filters(current, filters):
            continue
        if current.get("name"):
            shown["institution"] = current["name"]
            shown["country"] = current.get("country") or ""
        shown["sector"] = sector_of(current.get("type"))
        break
    return shown


def experience_years(first_year: object, year: int | None = None) -> int | None:
    """Years since the first paper, or ``None`` without one."""
    if not isinstance(first_year, int) or isinstance(first_year, bool):
        return None
    year = timezone.now().year if year is None else year
    return max(0, year - first_year)


# -- applying the filters ---------------------------------------------------

# A rejection by OpenAlex's own author filter, which does not say which
# institution filter the person failed.
SOURCE_REJECTED = "institution_filters"


@dataclass(frozen=True)
class FilterCheck:
    """``filters`` applied as of ``year``; the search's ``PeopleFilter``."""

    filters: SearchFilters
    year: int = field(default_factory=lambda: timezone.now().year)

    # -- what OpenAlex can narrow at the source ------------------------------
    #
    # Location, sector and "only at" narrow the works searches to papers that
    # list an author at a matching institution (semantic search takes "only
    # at" alone). That keeps the searches on the people the filters ask for,
    # but the filters test a person's current position, and a paper's listed
    # institutions are not that: the narrowing drops every matching paper
    # that lists no institution at all, or lists only the other ones of
    # someone with several, or an older or differently recorded one. People
    # who pass, with no matching paper left, would never be found.
    #
    # ``author_conditions`` covers them: the same three filters as one
    # condition tree on the author's current institutions. The search asks
    # OpenAlex for the authors of the keyword matches who meet it (the 200
    # with the most matching papers) and adds their papers to the narrowed
    # ones. That pass is a supplement that may fail or be skipped, so the
    # narrowing stays; each person is still checked in code (``failing_key``).
    #
    # "Not from" narrows nothing (a paper with one co-author at the excluded
    # organisation still credits the others), nor does "last published" (any
    # paper at all counts, not only a matching one); both are tested per
    # person, by OpenAlex's author lookup and in code.

    def min_year(self) -> int | None:
        """Earliest year a paper counts as "last published" in, or ``None``."""
        within = self.filters.published_within_years
        return self.year - within if within else None

    def _types(self) -> list[str]:
        sectors = self.filters.sectors
        if not sectors or len(sectors) == len(SECTORS):
            return []
        return [t for sector in sectors for t in SECTOR_TYPES[sector]]

    def _position_values(self, *, location: bool) -> list[tuple[str, list[str]]]:
        """Institution fields with the values that pass, per filter set:
        location and sector (only with ``location``) and "only at"."""
        values = []
        if location and self.filters.countries:
            values.append(("country_code", list(self.filters.countries)))
        types = self._types()
        if location and types:
            values.append(("type", types))
        if self.filters.institutions_include:
            values.append(
                ("lineage", [i for i, _n in self.filters.institutions_include])
            )
        return values

    def _institution_filters(
        self, prefix: str, *, location: bool, exclude: bool = False
    ) -> list:
        filters = [
            (f"{prefix}.{name}", "|".join(values))
            for name, values in self._position_values(location=location)
        ]
        if exclude:
            filters.extend(
                (f"{prefix}.lineage", f"!{i}")
                for i, _n in self.filters.institutions_exclude
            )
        return filters

    def works_filters(self) -> list[tuple[str, str]]:
        """Filters for the keyword works search (any author's institution)."""
        return self._institution_filters("authorships.institutions", location=True)

    def semantic_filters(self) -> list[tuple[str, str]]:
        """Filters semantic search accepts: institution lineage only."""
        return self._institution_filters("authorships.institutions", location=False)

    def author_filters(self) -> list[tuple[str, str]]:
        """Filters for the ``/authors`` lookup, on current institutions."""
        return self._institution_filters(
            "last_known_institutions", location=True, exclude=True
        )

    def author_conditions(self) -> dict | None:
        """Location, sector and "only at" as one condition tree on an author's
        current institutions, or ``None`` when none of them is set.

        The tree is a filter node of OpenAlex's query object: a leaf is
        ``{"column_id", "value"}``, a branch ``{"join", "filters"}``. The
        values of one filter are alternatives ("or"); the filters set are all
        required ("and"). Nothing in the tree ties the filters to one and the
        same institution of someone with several; ``failing_key`` does that.
        """
        nodes = []
        for name, values in self._position_values(location=True):
            leaves = [
                {"column_id": f"last_known_institutions.{name}", "value": value}
                for value in values
            ]
            nodes.append(
                leaves[0] if len(leaves) == 1 else {"join": "or", "filters": leaves}
            )
        if not nodes:
            return None
        return nodes[0] if len(nodes) == 1 else {"join": "and", "filters": nodes}

    def source_keys(self) -> list[str]:
        """The set filters ``author_filters`` tests."""
        return [key for key in INSTITUTION_KEYS if self.filters.is_set(key)]

    # -- who passes ---------------------------------------------------------

    def rejection(self, author: dict) -> str | None:
        """The first filter an OpenAlex author record fails, or ``None``."""
        return self.failing_key(person_values(author))

    def failing_key(self, values: dict) -> str | None:
        """The first filter ``person_values``-shaped ``values`` fail, or ``None``.

        For someone with several current institutions the key is the first
        filter that no institution passing the earlier ones satisfies.
        """
        institutions = [
            i for i in values.get("current_institutions") or [] if isinstance(i, dict)
        ]
        return (
            self._position_failure(institutions)
            or self._exclude_failure(institutions)
            or self._published_failure(values)
            or self._experience_failure(values)
        )

    def _position_failure(self, institutions: list[dict]) -> str | None:
        """Countries, sectors or "only at", whichever fails first."""
        filters = self.filters
        include = {i for i, _n in filters.institutions_include}
        steps = (
            (
                COUNTRIES_KEY,
                filters.countries,
                lambda i: i.get("country") in filters.countries,
            ),
            (
                SECTORS_KEY,
                filters.sectors,
                lambda i: sector_of(i.get("type")) in filters.sectors,
            ),
            (
                INCLUDE_KEY,
                include,
                lambda i: bool(set(i.get("lineage") or ()) & include),
            ),
        )
        # Location, sector and "only at" describe one position, so one and the
        # same current institution has to satisfy all of those that are set:
        # each narrows the institutions the next is tested on.
        matching = institutions
        for key, active, test in steps:
            if not active:
                continue
            matching = [i for i in matching if test(i)]
            if not matching:
                return key
        return None

    def _exclude_failure(self, institutions: list[dict]) -> str | None:
        # "Not from" is about the person: any current institution in it fails.
        exclude = {i for i, _n in self.filters.institutions_exclude}
        if not exclude:
            return None
        lineages = [set(i.get("lineage") or ()) for i in institutions]
        if not lineages or any(lineage & exclude for lineage in lineages):
            return EXCLUDE_KEY
        return None

    def _published_failure(self, values: dict) -> str | None:
        if not self.filters.published_within_years:
            return None
        last = values.get("last_paper_year")
        if not isinstance(last, int) or last < self.min_year():
            return PUBLISHED_KEY
        return None

    def _experience_failure(self, values: dict) -> str | None:
        if not self.filters.experience:
            return None
        years = experience_years(values.get("first_paper_year"), self.year)
        if years is None or not any(
            low <= years and (high is None or years <= high)
            for low, high in (EXPERIENCE_RANGES[r] for r in self.filters.experience)
        ):
            return EXPERIENCE_KEY
        return None

    def passes(self, values: dict) -> bool:
        return self.failing_key(values) is None

    def describe(self) -> str:
        return describe(self.filters)

    def describe_keys(self, keys: list[str]) -> str:
        return " or ".join(KEY_NAMES[key] for key in keys)


# -- how filters read in the chat --------------------------------------------

KEY_NAMES = {
    COUNTRIES_KEY: "location",
    SECTORS_KEY: "sector",
    INCLUDE_KEY: "institutions (only at)",
    EXCLUDE_KEY: "institutions (not from)",
    PUBLISHED_KEY: "last published",
    EXPERIENCE_KEY: "research experience",
}


def _names(pairs) -> str:
    return ", ".join(name for _id, name in pairs)


def describe(filters: SearchFilters) -> str:
    """The filters in one line, e.g. ``Germany, France; industry only``."""
    parts = []
    if filters.countries:
        parts.append(", ".join(country_name(code) for code in filters.countries))
    if filters.sectors:
        parts.append(" or ".join(filters.sectors) + " only")
    if filters.institutions_include:
        parts.append(f"only at {_names(filters.institutions_include)}")
    if filters.institutions_exclude:
        parts.append(f"not from {_names(filters.institutions_exclude)}")
    if filters.published_within_years:
        years = filters.published_within_years
        parts.append(
            "published in the last year"
            if years == 1
            else f"published in the last {years} years"
        )
    if filters.experience:
        parts.append(f"{' or '.join(filters.experience)} years since first paper")
    return "; ".join(parts) if parts else "none"


def changed_line(filters: SearchFilters) -> str:
    """The chat line a recruiter's filter change writes."""
    return f"Filters changed: {describe(filters)}"
