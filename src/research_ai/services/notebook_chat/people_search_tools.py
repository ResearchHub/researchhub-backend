"""People search over OpenAlex for the assistant chat: ``find_people``.

Given expertise described in plain words, the tool returns a ranked list of
researchers, each backed by the OpenAlex works of theirs that matched. Every
name, institution, metric and paper comes from OpenAlex; the model only
supplies the description, so it can select and summarize people but never
invent one.

How one call works:

1. Search OpenAlex works for the description. Semantic (embedding) search and
   keyword search over titles and abstracts run in parallel, and their
   rankings are fused by reciprocal rank fusion, as ``search_works`` does.
   Keyword search runs on the model's short ``keywords`` when it gives them,
   because OpenAlex requires every word and a long description matches nothing.
2. Credit each author of each matched work (see ``_rank_people``), group the
   credit by author, and rank.
3. Look up only the top N authors, in one batched ``/authors`` request per
   ``_AUTHOR_BATCH`` ids, for their current institution and metrics.

A failed search or lookup is reported in ``notes`` and the call returns what
it has; it fails only when no search succeeded.

A caller may give the toolset a ``PeopleFilter`` (the recruiting search's
saved filters), read at every call. With one set, only people who pass it
are returned, and the search changes shape (``_find_filtered``): both
searches are narrowed by the filter's works filters, the author lookup is
filtered by OpenAlex too and every record is checked in code, and the
keyword search keeps paging until enough people pass, up to
``_MAX_KEYWORD_PAGES`` pages or ``_FILTERED_SEARCH_SECONDS``. Narrowing by a
paper's institutions loses people who pass on their current position, so a
current-position pass (``_position_query``) runs beside the two searches and
adds the keyword matches of the authors who meet the filter's conditions
now. Without a filter, requests are exactly as above.
"""

import heapq
import json
import logging
import math
import re
import threading
import time
import unicodedata
import urllib.parse
from collections import Counter
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Protocol

import requests

from research_ai.services.agent import Tool, Toolset
from utils.openalex import OpenAlex, normalize_openalex_id, work_venue

logger = logging.getLogger(__name__)

FIND_PEOPLE = "find_people"

DEFAULT_PEOPLE = 25
MAX_PEOPLE = 100
_DEFAULT_MAX_CALLS = 3  # per-turn ceiling on find_people calls
_MAX_DESCRIPTION_CHARS = 2000  # OpenAlex caps a semantic query here
_MAX_KEYWORD_CHARS = 300  # keyword search ANDs its terms; a long query finds nothing
_SEMANTIC_WORKS = 50  # OpenAlex returns at most 50 semantic results in total
_MIN_KEYWORD_WORKS = 50
_MAX_KEYWORD_WORKS = 200  # OpenAlex's largest page
_AUTHOR_BATCH = 100  # ids per /authors request (OpenAlex ORs up to 100 values)
# Two searches plus the author batches for MAX_PEOPLE.
_MAX_REQUESTS_PER_CALL = 2 + math.ceil(MAX_PEOPLE / _AUTHOR_BATCH)
_RRF_K = 60  # reciprocal rank fusion damping (the standard constant)

# With a filter set: keyword pages of _MAX_KEYWORD_WORKS, and when to stop.
_MAX_KEYWORD_PAGES = 10
_FILTERED_SEARCH_SECONDS = 20.0
_MAX_FILTERED_AUTHOR_REQUESTS = 30
# The current-position pass: one grouped query, waited for this long, for at
# most this many authors (OpenAlex's largest page of groups), then their
# matching papers, _AUTHOR_BATCH authors a request.
_POSITION_PASS_SECONDS = 8.0
_POSITION_PEOPLE = 200
_POSITION_PASS_REQUESTS = 1 + math.ceil(_POSITION_PEOPLE / _AUTHOR_BATCH)
# OpenAlex caps a request line at 8,190 bytes; a query encoded past this
# (dozens of countries with a long institution list) is not sent.
_MAX_POSITION_QUERY_BYTES = 7000
_MAX_FILTERED_REQUESTS = (
    1 + _MAX_KEYWORD_PAGES + _MAX_FILTERED_AUTHOR_REQUESTS + _POSITION_PASS_REQUESTS
)
# A person whose record could not be fetched cannot be shown to pass.
_UNVERIFIED = "unverified"

# Authorship credit (see ``_rank_people``).
_LEAD_CREDIT = 1.0  # first, last or corresponding author
_MIDDLE_CREDIT = 0.25
_CONSORTIUM_AUTHORS = 20  # at or above: middle authors get no credit

_WORKS_PER_PERSON = 3  # matched works listed per person; the total is reported
_MAX_TITLE_CHARS = 200
_MAX_VENUE_CHARS = 120
# Well under the toolset's 128 KiB backstop; past it, works per person shrink.
_RESULT_BYTE_BUDGET = 96 * 1024

# Research outputs a person can be credited for; drops letters, errata,
# paratext, datasets, conference abstracts and the like.
_WORK_TYPES = "article|review|preprint|book-chapter|dissertation"
_WORK_FIELDS = "id,doi,display_name,publication_year,type,primary_location,authorships"
# The works field the keyword search matches on.
_KEYWORD_FIELD = "title_and_abstract.search"
# With the keyword search's score, to merge two result sets of one query.
_SCORED_WORK_FIELDS = _WORK_FIELDS + ",relevance_score"
_AUTHOR_FIELDS = (
    "id,display_name,orcid,works_count,cited_by_count,summary_stats,"
    "last_known_institutions"
)
# Characters with a meaning inside an OpenAlex filter value.
_FILTER_SYNTAX = re.compile(r"[,|:]")
_AUTHOR_ID = re.compile(r"^A\d+$")

_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "description": {
            "type": "string",
            "description": "The expertise wanted, in plain words: the topic, "
            "methods, systems or organisms, as a paper abstract would put "
            "them. Leave out names, places, seniority and other "
            "requirements; filter the returned people on those yourself.",
        },
        "keywords": {
            "type": "string",
            "description": "Three to eight words naming the core topic or "
            "method, as a paper's title would. A paper matches only if it "
            "has every word, so keep this short and leave out anything "
            "optional. Give it whenever the description runs past a few "
            "words; without it the description itself is used.",
        },
        "year_from": {
            "type": "integer",
            "description": "Optional earliest publication year of the "
            "matching papers, inclusive. Set it to find people active in the "
            "area recently.",
        },
        "max_people": {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_PEOPLE,
            "description": f"How many people to return (default "
            f"{DEFAULT_PEOPLE}, at most {MAX_PEOPLE}).",
        },
    },
    "required": ["description"],
}


class PeopleFilter(Protocol):
    """Rules every returned person must pass (see the module docstring).

    The works filters keep the searches on papers from matching
    institutions; ``author_conditions`` finds the passing people those
    filters lose, and ``rejection`` has the final word on everyone.

    Filter lists are ``(key, value)`` pairs, joined into OpenAlex's
    ``filter`` parameter; a key may repeat (OpenAlex ANDs them).
    """

    def works_filters(self) -> list[tuple[str, str]]:
        """Extra filters for the keyword works search."""

    def semantic_filters(self) -> list[tuple[str, str]]:
        """Extra filters semantic search accepts."""

    def author_filters(self) -> list[tuple[str, str]]:
        """Extra filters for the ``/authors`` lookup."""

    def author_conditions(self) -> dict | None:
        """What the works filters ask of a paper's institutions, asked of an
        author's current ones: a filter node of OpenAlex's query object, or
        ``None`` when the works filters narrow nothing."""

    def source_keys(self) -> list[str]:
        """The rule names ``author_filters`` stands for."""

    def rejection(self, author: dict) -> str | None:
        """The rule an author record fails, or ``None`` when it passes."""

    def describe(self) -> str:
        """The rules in one line."""

    def describe_keys(self, keys: list[str]) -> str:
        """Rule names in plain words."""


@dataclass
class _Match:
    """One matched work credited to one author."""

    work: dict
    position: str
    corresponding: bool
    credit: float
    rank: int  # the work's place in the fused ranking
    contribution: float  # what this work added to the person's score


@dataclass
class _Candidate:
    author_id: str
    name: str
    orcid: str | None
    institution: str | None
    country: str | None
    institution_year: int = 0
    score: float = 0.0
    matches: list[_Match] = field(default_factory=list)
    titles: set[str] = field(default_factory=set)
    merged_ids: list[str] = field(default_factory=list)
    # Names of the profiles folded in, so a later one must match them all.
    merged_names: list[str] = field(default_factory=list)
    # Institution and co-author ids on the matched works, to tell whether two
    # same-named profiles are one person (see ``_merge_split_profiles``).
    institution_ids: set[str] = field(default_factory=set)
    coauthor_ids: set[str] = field(default_factory=set)

    @property
    def lead_matches(self) -> int:
        return sum(1 for match in self.matches if match.credit >= _LEAD_CREDIT)

    @property
    def best_rank(self) -> int:
        return min(match.rank for match in self.matches)


def _norm_title(title: str) -> str:
    kept = [ch if ch.isalnum() else " " for ch in title.lower()]
    return " ".join("".join(kept).split())


def _bare_orcid(value: object) -> str | None:
    text = str(value or "").strip().rstrip("/")
    return text.rsplit("/", 1)[-1].upper() if text else None


def _year(value: object) -> int | None:
    try:
        year = int(value)
    except TypeError, ValueError:
        return None
    return year if 1000 <= year <= 9999 else None


def _bounded(value: object, *, default: int, maximum: int) -> int:
    try:
        number = int(value)
    except TypeError, ValueError:
        return default
    return max(1, min(number, maximum))


def _clip(text: object, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def _fuse(rankings: list[list[dict]]) -> list[tuple[float, dict]]:
    """Reciprocal rank fusion of work rankings, best first.

    A work's score is the sum of ``1 / (k + rank)`` over the rankings it
    appears in, so agreement between keyword and semantic search wins. Ties
    keep first-seen order (semantic before keyword), so the result is
    deterministic.
    """
    scores: dict[str, float] = {}
    works: dict[str, dict] = {}
    for ranking in rankings:
        for rank, work in enumerate(ranking, start=1):
            key = normalize_openalex_id(work.get("id")).upper()
            if not key:
                continue
            scores[key] = scores.get(key, 0.0) + 1.0 / (_RRF_K + rank)
            works.setdefault(key, work)
    order = sorted(scores, key=lambda key: -scores[key])
    return [(scores[key], works[key]) for key in order]


def _credit(position: str, corresponding: bool, author_count: int) -> float:
    if position in ("first", "last") or corresponding:
        return _LEAD_CREDIT
    if author_count >= _CONSORTIUM_AUTHORS:
        return 0.0
    return _MIDDLE_CREDIT


def _note_affiliation(candidate: _Candidate, authorship: dict, year: int | None):
    """Keep the affiliation of the person's most recent matched work.

    Only a fallback: the returned institution is OpenAlex's last known one
    for the author, when the author lookup succeeds.
    """
    institution = next((i for i in authorship.get("institutions") or [] if i), None)
    if institution is None:
        return
    if candidate.institution is not None and (year or 0) <= candidate.institution_year:
        return
    candidate.institution = institution.get("display_name")
    candidate.country = institution.get("country_code")
    candidate.institution_year = year or 0


def _rank_people(fused: list[tuple[float, dict]]) -> list[_Candidate]:
    """Every credited author of the fused works, best first.

    Scoring, in plain words:

    - Each matched work has a relevance: its fused rank score divided by the
      best work's, so the top work is 1.0 and the 50th of one list about 0.3.
    - Each author of a work earns ``relevance x credit``. Credit is 1.0 for a
      first, last or corresponding author and 0.25 for a middle author. On a
      work with ``_CONSORTIUM_AUTHORS`` or more authors a middle author earns
      nothing, so a consortium paper adds at most its few lead authors.
    - A person's score is the sum over their matched works, so several
      matching papers beat one of similar rank. A second record of the same
      paper (a preprint and its published version share a title) counts once.
    - People are one OpenAlex author id; two ids carrying the same ORCID are
      merged into the first one seen, and so are the split profiles that
      ``_merge_split_profiles`` recognises by name.
    - Ties break on more lead-author matches, then the better best-ranked
      work, then the author id, so the order is deterministic.
    """
    if not fused:
        return []
    top = fused[0][0]
    candidates: dict[str, _Candidate] = {}
    by_orcid: dict[str, str] = {}
    for rank, (score, work) in enumerate(fused, start=1):
        title = str(work.get("display_name") or "").strip()
        if title:
            _credit_work(
                work, _norm_title(title), rank, score / top, candidates, by_orcid
            )
    return _ordered(_merge_split_profiles(_ordered(candidates.values())))


def _credit_work(
    work: dict,
    title_key: str,
    rank: int,
    relevance: float,
    candidates: dict[str, _Candidate],
    by_orcid: dict[str, str],
):
    """Credit each author of one matched work, once per person and title."""
    authorships = [a for a in work.get("authorships") or [] if isinstance(a, dict)]
    year = _year(work.get("publication_year"))
    credited_here: set[str] = set()
    for authorship in authorships:
        author_id, orcid = _author_key(authorship, by_orcid)
        if not author_id:
            continue
        position, corresponding, credit = _authorship_credit(
            authorship, len(authorships)
        )
        if credit <= 0 or author_id in credited_here:
            continue
        candidate = _candidate_for(candidates, by_orcid, author_id, authorship, orcid)
        if title_key in candidate.titles:
            continue
        candidate.titles.add(title_key)
        credited_here.add(author_id)
        match = _Match(work, position, corresponding, credit, rank, relevance * credit)
        _add_match(candidate, match, authorship, authorships, year)


def _author_key(authorship: dict, by_orcid: dict[str, str]) -> tuple[str, str | None]:
    """The person's id (the first id seen with their ORCID) and bare ORCID."""
    author = authorship.get("author") or {}
    author_id = normalize_openalex_id(author.get("id")).upper()
    orcid = _bare_orcid(author.get("orcid"))
    if author_id and orcid:
        author_id = by_orcid.get(orcid, author_id)
    return author_id, orcid


def _authorship_credit(authorship: dict, author_count: int) -> tuple[str, bool, float]:
    position = str(authorship.get("author_position") or "middle")
    corresponding = bool(authorship.get("is_corresponding"))
    return position, corresponding, _credit(position, corresponding, author_count)


def _candidate_for(
    candidates: dict[str, _Candidate],
    by_orcid: dict[str, str],
    author_id: str,
    authorship: dict,
    orcid: str | None,
) -> _Candidate:
    """The person for ``author_id``, created on first sight."""
    candidate = candidates.get(author_id)
    if candidate is None:
        author = authorship.get("author") or {}
        candidate = candidates[author_id] = _Candidate(
            author_id=author_id,
            name=str(author.get("display_name") or "").strip(),
            orcid=orcid,
            institution=None,
            country=None,
        )
    if orcid:
        by_orcid.setdefault(orcid, author_id)
    return candidate


def _add_match(
    candidate: _Candidate,
    match: _Match,
    authorship: dict,
    authorships: list[dict],
    year: int | None,
):
    """Add one credited work to a person, with its affiliation and co-authors."""
    _note_affiliation(candidate, authorship, year)
    candidate.institution_ids.update(
        normalize_openalex_id(i.get("id")).upper()
        for i in authorship.get("institutions") or []
        if i and i.get("id")
    )
    candidate.coauthor_ids.update(
        normalize_openalex_id((other.get("author") or {}).get("id")).upper()
        for other in authorships
        if other is not authorship and (other.get("author") or {}).get("id")
    )
    candidate.score += match.contribution
    candidate.matches.append(match)


def _ordered(candidates) -> list[_Candidate]:
    return sorted(
        candidates,
        key=lambda c: (-c.score, -c.lead_matches, c.best_rank, c.author_id),
    )


def _name_parts(name: str) -> tuple[str, list[tuple[str, str | None]]] | None:
    """``(surname, [(initial, given name or None), ...])`` for a display name.

    Accents and punctuation are dropped. An upper-case token of up to three
    letters ("RC") is read as initials. None when the name has no given part.
    """
    ascii_name = (
        unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    )
    tokens = re.sub(r"[^A-Za-z\s]", " ", ascii_name).split()
    if len(tokens) < 2:
        return None
    given: list[tuple[str, str | None]] = []
    for token in tokens[:-1]:
        if len(token) == 1 or (token.isupper() and len(token) <= 3):
            given.extend((letter.lower(), None) for letter in token)
        else:
            given.append((token[0].lower(), token.lower()))
    return tokens[-1].lower(), given


def _same_name(a: str, b: str) -> bool:
    """Whether two display names can be the same person's.

    The surnames match, one name's initials start the other's ("R. Clay
    Reid", "RC Reid", "R Reid"), and given names spelled out in both agree
    ("Yang Wang" and "Yan Wang" never match).
    """
    parts_a, parts_b = _name_parts(a), _name_parts(b)
    if parts_a is None or parts_b is None or parts_a[0] != parts_b[0]:
        return False
    given_a, given_b = parts_a[1], parts_b[1]
    for (initial_a, full_a), (initial_b, full_b) in zip(given_a, given_b):
        if initial_a != initial_b:
            return False
        if full_a and full_b and full_a != full_b:
            return False
    return True


def _linked(a: _Candidate, b: _Candidate) -> bool:
    return bool(
        a.institution_ids & b.institution_ids or a.coauthor_ids & b.coauthor_ids
    )


def _coauthored(a: _Candidate, b: _Candidate) -> bool:
    """Whether the two appear on one matched work, which makes them two people."""
    ids_a = {a.author_id, *a.merged_ids}
    ids_b = {b.author_id, *b.merged_ids}
    return bool(ids_a & b.coauthor_ids or ids_b & a.coauthor_ids)


def _same_person(kept: _Candidate, candidate: _Candidate) -> bool:
    """Whether ``candidate`` is a split profile of ``kept`` (see below)."""
    if kept.orcid and candidate.orcid and kept.orcid != candidate.orcid:
        return False
    return (
        all(_same_name(n, candidate.name) for n in (kept.name, *kept.merged_names))
        and _linked(kept, candidate)
        and not _coauthored(kept, candidate)
    )


def _merge_split_profiles(ranked: list[_Candidate]) -> list[_Candidate]:
    """Fold OpenAlex split profiles of one person into their best-ranked one.

    OpenAlex sometimes files one person's papers under several author ids
    ("R. Clay Reid", "RC Reid"). Two ids are taken as one person when their
    names match (``_same_name``), their matched works share an institution or
    a co-author, they do not carry different ORCIDs, and they never appear on
    the same matched work: two names on one paper are two contributors, even
    "A. Smith" beside "Alex Smith". A matching name alone is not enough:
    "Chilin Li" and "C. Y. Li" in one field are often two people. A name must
    also match every name already folded in: once "J. Smith" has taken "John
    Smith", "Jane Smith" stays a separate person. The kept person lists the
    folded ids in ``merged_ids`` and takes their matched works, so the
    evidence stays.
    """
    kept: list[_Candidate] = []
    by_surname: dict[str, list[_Candidate]] = {}
    for candidate in ranked:
        parts = _name_parts(candidate.name)
        # A name without a given part is never merged, so it joins no group.
        peers = by_surname.setdefault(parts[0], []) if parts else []
        target = next((p for p in peers if _same_person(p, candidate)), None)
        if target is None:
            kept.append(candidate)
            peers.append(candidate)
        else:
            _absorb(target, candidate)
    return kept


def _absorb(target: _Candidate, candidate: _Candidate):
    """Fold ``candidate``'s id, name, ORCID, links and new works into ``target``."""
    target.merged_ids.append(candidate.author_id)
    target.merged_names.append(candidate.name)
    target.orcid = target.orcid or candidate.orcid
    target.institution_ids |= candidate.institution_ids
    target.coauthor_ids |= candidate.coauthor_ids
    for match in candidate.matches:
        key = _norm_title(str(match.work.get("display_name") or ""))
        if key not in target.titles:
            target.titles.add(key)
            target.matches.append(match)
            target.score += match.contribution


def _work_view(match: _Match) -> dict:
    work = match.work
    view = {
        "title": _clip(work.get("display_name"), _MAX_TITLE_CHARS),
        "year": work.get("publication_year"),
        "venue": _clip(work_venue(work), _MAX_VENUE_CHARS),
        "url": str(work.get("doi") or work.get("id") or ""),
        "author_position": match.position,
        "author_count": len(work.get("authorships") or []),
    }
    if match.corresponding:
        view["corresponding"] = True
    return view


def _person_view(
    candidate: _Candidate,
    record: dict | None,
    rank: int,
    *,
    works: int | None = _WORKS_PER_PERSON,
) -> dict:
    """One returned person: OpenAlex's author record over the matched works'.

    ``works`` bounds the matched works listed; ``None`` lists every one.
    """
    record = record or {}
    institutions = [i for i in record.get("last_known_institutions") or [] if i]
    if institutions:
        institution = institutions[0].get("display_name")
        country = institutions[0].get("country_code")
    else:
        institution, country = candidate.institution, candidate.country
    stats = record.get("summary_stats") or {}
    # Strongest evidence first: the works that added most to the score.
    matches = sorted(candidate.matches, key=lambda m: (-m.contribution, m.rank))
    return {
        "rank": rank,
        "openalex_id": candidate.author_id,
        "openalex_url": f"https://openalex.org/{candidate.author_id}",
        "name": str(record.get("display_name") or candidate.name),
        "institution": institution,
        "country": country,
        "orcid": _bare_orcid(record.get("orcid")) or candidate.orcid,
        "h_index": stats.get("h_index"),
        "works_count": record.get("works_count"),
        "cited_by_count": record.get("cited_by_count"),
        "score": round(candidate.score, 3),
        **(
            {"merged_openalex_ids": candidate.merged_ids}
            if candidate.merged_ids
            else {}
        ),
        "matched_works_count": len(candidate.matches),
        "matched_works": [_work_view(match) for match in matches[:works]],
    }


def _size(result: dict) -> int:
    return len(json.dumps(result).encode("utf-8"))


def _fit(result: dict) -> dict:
    """List fewer works per person until the result fits the byte budget.

    ``matched_works_count`` still says how many matched, so nothing is hidden
    from the model, only abbreviated.
    """
    keep = _WORKS_PER_PERSON
    while keep > 1 and _size(result) > _RESULT_BYTE_BUDGET:
        keep -= 1
        for person in result["people"]:
            person["matched_works"] = person["matched_works"][:keep]
    return result


class PeopleSearchToolset:
    """The ``find_people`` tool over an injected OpenAlex client.

    Args:
        oa_client: OpenAlex client; defaults to a real one. Injected so tests
            mock it.
        max_calls: Per-turn ceiling on calls; a toolset lives for one turn.
        people_sink: Optional callable given every returned person with all
            of their matched works, before the result is abbreviated for the
            model. A flow that must keep what the search found (the
            recruiting list) records it here. A sink that raises leaves the
            result intact and adds a note. Each person given to the sink also
            carries ``openalex_author``: the ``last_known_institutions``,
            ``counts_by_year`` and ``affiliations`` of their author record,
            as far as they were fetched.
        people_filter: Optional callable returning the ``PeopleFilter`` in
            force, or ``None``; called at every search, so a filter changed
            mid-turn applies to the next search.
        author_fields: Author record fields to fetch beyond the default.
        search_sink: Optional callable given the arguments of each search that
            went through (not one that was refused or failed), to run again
            later. One that raises is logged and changes nothing.
        report_pool_size: Whether the result says how many works matched and
            people were found (``works_matched``, ``people_found``, and the
            semantic-only note's paper count). Off for recruiting, which
            never says how many were searched or found.
        clock: Monotonic seconds, for the filtered search's time limit.

    ``shortfall`` counts, per rule, the people it ruled out of the filtered
    searches that found fewer people than asked for (see ``tightest_rules``).
    """

    def __init__(
        self,
        *,
        oa_client: OpenAlex | None = None,
        max_calls: int = _DEFAULT_MAX_CALLS,
        people_sink: Callable[[list[dict]], None] | None = None,
        people_filter: Callable[[], PeopleFilter | None] | None = None,
        author_fields: tuple[str, ...] = (),
        clock: Callable[[], float] = time.monotonic,
        report_pool_size: bool = True,
        search_sink: Callable[[dict], None] | None = None,
    ):
        self._oa = oa_client or OpenAlex()
        self.max_calls = max_calls
        self._calls_used = 0
        self._people_sink = people_sink
        self._people_filter = people_filter
        self._author_fields = ",".join(
            [_AUTHOR_FIELDS, *(f for f in author_fields if f not in _AUTHOR_FIELDS)]
        )
        self._clock = clock
        self._report_pool_size = report_pool_size
        self._search_sink = search_sink
        self.shortfall: Counter = Counter()

    def build_tools(self) -> list[Tool]:
        return [
            Tool(
                name=FIND_PEOPLE,
                description=(
                    "Find researchers with a given expertise, for a recruiting "
                    "or collaboration brief. Describe the expertise in plain "
                    "words; the tool searches OpenAlex for matching papers, "
                    "groups them by author, and returns people ranked by how "
                    "much of the matching work they led (first, last or "
                    "corresponding authorship counts most). Each person comes "
                    "with their OpenAlex id, name, current institution and "
                    "country, ORCID, h-index, works and citation counts, and "
                    "the matching papers that put them on the list. These "
                    "records are ground truth from OpenAlex: present people "
                    "only from these results, and never change or add a "
                    "name, institution, metric or paper. Institutions are "
                    "OpenAlex's last known ones and can be out of date. "
                    f"Returns {DEFAULT_PEOPLE} people by default, up to "
                    f"{MAX_PEOPLE}. Limited to {self.max_calls} calls per "
                    "turn; use get_author or get_author_works to look closer "
                    "at one person."
                    + (
                        " The search's saved filters are applied on the "
                        "server: everyone returned passes them, and the "
                        "result names them under filters."
                        if self._people_filter is not None
                        else ""
                    )
                ),
                input_schema=_INPUT_SCHEMA,
                handler=self.find_people,
            )
        ]

    def as_toolset(self) -> Toolset:
        return Toolset(self.build_tools())

    def find_people(self, args: dict) -> dict:
        args = args or {}
        description = " ".join(str(args.get("description") or "").split())
        if not description:
            return {"error": "description is required"}
        if self._calls_used >= self.max_calls:
            return {
                "error": (
                    f"People search budget exhausted ({self.max_calls} calls "
                    "this turn). Work from the people already found."
                )
            }
        self._calls_used += 1
        count = _bounded(
            args.get("max_people"), default=DEFAULT_PEOPLE, maximum=MAX_PEOPLE
        )
        year_from = _year(args.get("year_from"))
        # Keyword search needs every word in a paper, so a long description
        # matches nothing; the model's own short keywords are used when given.
        given_keywords = " ".join(str(args.get("keywords") or "").split())
        keywords = given_keywords or description
        keyword_query = _FILTER_SYNTAX.sub(" ", keywords)[:_MAX_KEYWORD_CHARS]
        keyword_query = " ".join(keyword_query.split())
        people_filter = self._people_filter() if self._people_filter else None
        if people_filter is not None:
            result = self._find_filtered(
                description, keyword_query, count, year_from, people_filter
            )
        else:
            result = self._find_unfiltered(description, keyword_query, count, year_from)
        if self._search_sink is not None and "error" not in result:
            self._keep_search(
                {
                    "description": description[:_MAX_DESCRIPTION_CHARS],
                    "keywords": given_keywords[:_MAX_KEYWORD_CHARS],
                    "year_from": year_from,
                    "max_people": count,
                }
            )
        return result

    def _keep_search(self, search: dict) -> None:
        kept = {key: value for key, value in search.items() if value}
        try:
            self._search_sink(kept)
        except Exception:  # noqa: BLE001 - the search result still stands
            logger.exception("find_people: could not keep the search")

    def _find_unfiltered(
        self,
        description: str,
        keyword_query: str,
        count: int,
        year_from: int | None,
    ) -> dict:
        """``find_people`` with no filter set."""
        call = _Call(self._oa, author_fields=self._author_fields)

        filters = {"type": _WORK_TYPES}
        if year_from:
            filters["publication_year"] = f">{year_from - 1}"
        keyword_works = min(_MAX_KEYWORD_WORKS, max(_MIN_KEYWORD_WORKS, 2 * count))
        with ThreadPoolExecutor(max_workers=2) as pool:
            semantic = pool.submit(
                call.works,
                "semantic search",
                {
                    "search.semantic": description[:_MAX_DESCRIPTION_CHARS],
                    "filter": _filter_param(filters),
                    "per-page": _SEMANTIC_WORKS,
                },
            )
            keyword = pool.submit(
                call.works,
                "keyword search",
                {
                    "filter": _filter_param({**filters, _KEYWORD_FIELD: keyword_query}),
                    "per-page": keyword_works,
                },
            )
            rankings = [semantic.result(), keyword.result()]
        if all(ranking is None for ranking in rankings):
            return {
                "error": "OpenAlex search failed; try again shortly.",
                "notes": call.notes,
            }

        if rankings[0] and rankings[1] == []:
            call.notes.append(
                "Keyword search matched no papers, so these people come from "
                "semantic search alone (at most "
                f"{_SEMANTIC_WORKS} papers). Pass shorter keywords to widen it."
                if self._report_pool_size
                else "Keyword search matched no papers, so these people come "
                "from semantic search alone. Pass shorter keywords to widen it."
            )
        fused = _fuse([ranking for ranking in rankings if ranking])
        ranked = _rank_people(fused)
        chosen = ranked[:count]
        records = call.authors([candidate.author_id for candidate in chosen])
        return self._result(
            call, description, year_from, fused, ranked, chosen, records
        )

    def _result(
        self,
        call: _Call,
        description: str,
        year_from: int | None,
        fused: list,
        ranked: list[_Candidate],
        chosen: list[_Candidate],
        records: dict,
        *,
        filters: str | None = None,
    ) -> dict:
        people = [
            _person_view(candidate, records.get(candidate.author_id), rank)
            for rank, candidate in enumerate(chosen, start=1)
        ]
        if self._people_sink is not None and chosen:
            self._keep(call, chosen, records)
        result = {"description": description, "people": people}
        if self._report_pool_size:
            result["works_matched"] = len(fused)
            result["people_found"] = len(ranked)
        if year_from:
            result["year_from"] = year_from
        if filters is not None:
            result["filters"] = filters
        if call.notes:
            result["notes"] = call.notes
        # With a filter, the short-list note already says why.
        if not people and filters is None:
            result.setdefault("notes", []).append(
                "No matching papers with credited authors; describe the "
                "expertise differently or drop the year limit."
            )
        logger.info(
            "find_people: %d works, %d people, %d returned, %d OpenAlex requests",
            len(fused),
            len(ranked),
            len(people),
            call.requests,
        )
        return _fit(result)

    # -- with a filter set ---------------------------------------------------

    def _find_filtered(
        self,
        description: str,
        keyword_query: str,
        count: int,
        year_from: int | None,
        people_filter: PeopleFilter,
    ) -> dict:
        """``find_people`` with ``people_filter`` in force.

        Both searches take the filter's works filters (semantic search only
        those it accepts, institution lineage), and the keyword
        search takes ``_MAX_KEYWORD_WORKS`` papers a page. After each page
        the fused ranking's leading people are looked up, best first, in
        ``/authors`` batches that OpenAlex itself filters on their current
        institutions; each returned record is then checked in code against
        every rule. Paging stops once ``count`` people pass, the keyword
        search runs out, ``_MAX_KEYWORD_PAGES`` pages are read, or
        ``_FILTERED_SEARCH_SECONDS`` have passed.

        The current-position pass runs beside the two searches when the
        filter has ``author_conditions``: one query for the authors of the
        keyword matches who meet them now, then those authors' matching
        papers, merged into the keyword pages by score. It only ever adds
        papers. A query that fails, is refused, or is not back
        ``_POSITION_PASS_SECONDS`` after the search began is dropped without
        a note, and the search goes on as it would without the pass.
        """
        deadline = self._clock() + _FILTERED_SEARCH_SECONDS
        call = _Call(
            self._oa,
            author_fields=self._author_fields,
            max_requests=_MAX_FILTERED_REQUESTS,
        )
        base = [("type", _WORK_TYPES)]
        if year_from:
            base.append(("publication_year", f">{year_from - 1}"))
        search = (_KEYWORD_FIELD, keyword_query)
        keyword_filter = _filter_param([*base, *people_filter.works_filters(), search])
        position_query = _position_query(
            keyword_query, year_from, people_filter.author_conditions()
        )
        # The score is asked for only when there may be papers to merge by it.
        keyword_fields = _SCORED_WORK_FIELDS if position_query else _WORK_FIELDS

        def keyword_page(page: int):
            return call.works(
                "keyword search",
                {
                    "filter": keyword_filter,
                    "per-page": _MAX_KEYWORD_WORKS,
                    "page": page,
                },
                fields=keyword_fields,
            )

        # Not a ``with`` block: leaving one waits for every thread, and the
        # current-position query is given up on while it may still be running.
        pool = ThreadPoolExecutor(max_workers=3)
        try:
            started = time.monotonic()
            position_future = pool.submit(call.position_people, position_query)
            semantic_future = pool.submit(
                call.works,
                "semantic search",
                {
                    "search.semantic": description[:_MAX_DESCRIPTION_CHARS],
                    "filter": _filter_param([*base, *people_filter.semantic_filters()]),
                    "per-page": _SEMANTIC_WORKS,
                },
            )
            first_page = pool.submit(keyword_page, 1)
            semantic, keyword = semantic_future.result(), first_page.result()
            if semantic is None and keyword is None:
                return {
                    "error": "OpenAlex search failed; try again shortly.",
                    "notes": call.notes,
                }
            position_people = _within(
                position_future,
                _POSITION_PASS_SECONDS - (time.monotonic() - started),
            )
        finally:
            pool.shutdown(wait=False)
        position_works = call.position_works(position_people or [], [*base, search])
        lookup = _FilteredLookup(call, people_filter, count)
        works = list(keyword or [])
        pages = 1
        more = keyword is not None and len(keyword) >= _MAX_KEYWORD_WORKS
        while True:
            keyword_ranking = _merge_by_relevance(works, position_works)
            fused = _fuse(
                [ranking for ranking in (semantic, keyword_ranking) if ranking]
            )
            ranked = _rank_people(fused)
            # The first round always looks people up, however slow the search.
            passing = lookup.fill(
                ranked, deadline=deadline, clock=self._clock, at_least_once=pages == 1
            )
            if (
                len(passing) >= count
                or not more
                or pages >= _MAX_KEYWORD_PAGES
                or self._clock() >= deadline
                # No lookups left to check a new page's people with.
                or call.author_requests >= _MAX_FILTERED_AUTHOR_REQUESTS
            ):
                break
            pages += 1
            page = keyword_page(pages)
            if page is None:
                break
            works.extend(page)
            more = len(page) >= _MAX_KEYWORD_WORKS
        chosen = passing[:count]
        if len(chosen) < count:
            self.shortfall.update(lookup.failures())
            call.notes.append(lookup.short_note(people_filter))
        logger.info(
            "find_people (filtered): %d keyword pages, %d people checked, "
            "current-position pass: %s",
            pages,
            len(lookup.verdicts),
            _pass_summary(position_query, position_people, position_works),
        )
        return self._result(
            call,
            description,
            year_from,
            fused,
            ranked,
            chosen,
            lookup.records,
            filters=people_filter.describe(),
        )

    def _keep(self, call: _Call, chosen: list[_Candidate], records: dict) -> None:
        full = []
        for rank, candidate in enumerate(chosen, start=1):
            record = records.get(candidate.author_id)
            person = _person_view(candidate, record, rank, works=None)
            if record:
                person["openalex_author"] = {
                    key: record.get(key)
                    for key in (
                        "last_known_institutions",
                        "counts_by_year",
                        "affiliations",
                    )
                    if key in record
                }
            full.append(person)
        try:
            self._people_sink(full)
        except Exception:  # noqa: BLE001 - the search result still stands
            logger.exception("find_people: could not keep the people found")
            call.notes.append(
                "These people could not be saved, so they cannot be put on a "
                "list yet; search again shortly."
            )


class _FilteredLookup:
    """Who has been checked against a ``PeopleFilter`` in one call.

    ``verdicts`` maps an author id to ``None`` (passes) or the rule they
    failed; ``records`` keeps the author records of those who pass.
    """

    def __init__(self, call: _Call, people_filter: PeopleFilter, count: int):
        self._call = call
        self._filter = people_filter
        self._count = count
        self.verdicts: dict[str, str | None] = {}
        self.records: dict[str, dict] = {}

    def fill(
        self,
        ranked: list[_Candidate],
        *,
        deadline: float,
        clock: Callable[[], float],
        at_least_once: bool = False,
    ) -> list[_Candidate]:
        """The leading people of ``ranked`` who pass, looking up whom it must.

        Looks up the first unchecked people, a batch at a time, until the
        first ``count`` people not known to fail are all known to pass, or
        time or requests run out. A batch starts at the best-ranked unchecked
        person and runs on down the ranking, so one request settles many.
        With ``at_least_once`` the first batch is looked up even past the
        deadline.
        """
        checked = False
        passing, settled = self._leading(ranked)
        while not settled and self._may_look_up(
            deadline, clock, deadline_applies=checked or not at_least_once
        ):
            batch = [c.author_id for c in ranked if c.author_id not in self.verdicts]
            self._check(batch[:_AUTHOR_BATCH])
            checked = True
            passing, settled = self._leading(ranked)
        return passing

    def _leading(self, ranked: list[_Candidate]) -> tuple[list[_Candidate], bool]:
        """Who passes among the first ``count`` people not known to fail, and
        whether all of those are known to pass."""
        window = []
        for candidate in ranked:
            verdict = self.verdicts.get(candidate.author_id, _UNCHECKED)
            if verdict is None or verdict is _UNCHECKED:
                window.append(candidate)
                if len(window) >= self._count:
                    break
        passing = [c for c in window if self.verdicts.get(c.author_id, 0) is None]
        return passing, len(passing) == len(window)

    def _may_look_up(
        self, deadline: float, clock: Callable[[], float], *, deadline_applies: bool
    ) -> bool:
        """Whether requests and, when it applies, time are left for a batch."""
        if self._call.author_requests >= _MAX_FILTERED_AUTHOR_REQUESTS:
            return False
        return not (deadline_applies and clock() >= deadline)

    def _check(self, batch: list[str]) -> None:
        response = self._call.filtered_authors(batch, self._filter.author_filters())
        if response is None:
            self.verdicts.update(dict.fromkeys(batch, _UNVERIFIED))
            return
        for author_id in batch:
            record = response.get(author_id)
            if record is None:
                # OpenAlex's own filter left them out.
                self.verdicts[author_id] = _SOURCE_REJECTED
                continue
            verdict = self._filter.rejection(record)
            self.verdicts[author_id] = verdict
            if verdict is None:
                self.records[author_id] = record

    def failures(self) -> Counter:
        """How many people each rule ruled out."""
        return Counter(
            verdict
            for verdict in self.verdicts.values()
            if verdict is not None and verdict != _UNVERIFIED
        )

    def short_note(self, people_filter: PeopleFilter) -> str:
        """Why the call returned fewer people than asked, without numbers."""
        tightest = tightest_rules(self.failures(), people_filter)
        if tightest is None:
            return (
                "Fewer people than asked were found under the saved filters "
                f"({people_filter.describe()}): the search ran out of matching "
                "papers. Say the list is short; try broader keywords."
            )
        return (
            "Fewer people than asked pass the saved filters "
            f"({people_filter.describe()}). The filter that ruled out the "
            f"most people: {tightest}. Say the list "
            "is short and name that filter; do not loosen it yourself."
        )


_UNCHECKED = object()
_SOURCE_REJECTED = "source"


def tightest_rules(failures: Counter, people_filter: PeopleFilter) -> str | None:
    """The rule that ruled out the most people, in plain words (several when
    OpenAlex's own filter does not say which), or ``None`` if none did."""
    if not failures:
        return None
    tightest, _count = failures.most_common(1)[0]
    keys = people_filter.source_keys() if tightest == _SOURCE_REJECTED else [tightest]
    return people_filter.describe_keys(keys)


def _filter_param(filters: dict | list[tuple[str, str]]) -> str:
    pairs = filters.items() if isinstance(filters, dict) else filters
    return ",".join(f"{key}:{value}" for key, value in pairs)


def _position_query(
    keyword_query: str, year_from: int | None, conditions: dict | None
) -> dict | None:
    """The current-position pass's query, as an OpenAlex query object.

    It takes the works the keyword search matches (before any narrowing by
    institution), groups them by author, keeps the authors who meet
    ``conditions`` and counts each one's matching papers; OpenAlex returns
    the authors with the most first. ``None`` when there are no conditions
    or the query is too long to send.
    """
    if not conditions or not keyword_query:
        return None
    rows: list[dict] = [
        {
            "column_id": _KEYWORD_FIELD,
            "value": keyword_query,
            "operator": "has",
        },
        {
            "join": "or",
            "filters": [
                {"column_id": "type", "value": work_type}
                for work_type in _WORK_TYPES.split("|")
            ],
        },
    ]
    if year_from:
        rows.append(
            {"column_id": "publication_year", "value": year_from - 1, "operator": ">"}
        )
    query = {
        "get_rows": "works",
        "filter_rows": rows,
        "group_by": [{"column_id": "authorships.author.id", "where": conditions}],
        "calculate": [{"measure": "count"}],
    }
    if len(urllib.parse.quote(_compact_json(query), safe="")) > (
        _MAX_POSITION_QUERY_BYTES
    ):
        logger.info("find_people: current-position query too long to send")
        return None
    return query


def _compact_json(value: dict) -> str:
    return json.dumps(value, separators=(",", ":"))


def _within(future: Future, seconds: float):
    """The future's result if it is there within ``seconds``, else ``None``."""
    try:
        return future.result(timeout=max(0.0, seconds))
    except TimeoutError:
        logger.info("find_people: current-position query not back in time")
        return None


def _relevance(work: dict) -> float:
    score = work.get("relevance_score")
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        return 0.0
    return float(score)


def _merge_by_relevance(ranked: list[dict], extra: list[dict]) -> list[dict]:
    """``ranked`` with the works of ``extra`` it lacks slotted in by score.

    Both lists answer one keyword query, so their ``relevance_score`` values
    compare. ``ranked`` keeps its own order whatever its scores say, and at
    equal scores its work comes first. A work without a score counts as
    scoring nothing. Without ``extra``, ``ranked`` is returned as it is.
    """
    if not extra:
        return ranked
    seen = {normalize_openalex_id(work.get("id")).upper() for work in ranked}
    new = []
    for work in sorted(extra, key=lambda work: -_relevance(work)):
        key = normalize_openalex_id(work.get("id")).upper()
        if key and key not in seen:
            seen.add(key)
            new.append(work)
    return list(heapq.merge(ranked, new, key=lambda work: -_relevance(work)))


def _pass_summary(
    query: dict | None, people: list[str] | None, works: list[dict]
) -> str:
    """What the current-position pass did in one search, for the log."""
    if query is None:
        return "not run"
    if people is None:
        return "no answer"
    return f"{len(people)} people, {len(works)} papers"


def _reason(exc: Exception) -> str:
    """A failed request in a few words: the status and OpenAlex's own error
    types (``query_too_slow``) when it answered, else the exception's name."""
    response = getattr(exc, "response", None)
    if response is None:
        return type(exc).__name__
    try:
        errors = (response.json().get("validation") or {}).get("errors") or []
    except ValueError, AttributeError:
        errors = []
    types = ",".join(str(e.get("type")) for e in errors if isinstance(e, dict))
    return f"HTTP {response.status_code} {types}".strip()


class _Call:
    """The OpenAlex requests of one ``find_people`` call, bounded and noted.

    Failed requests become ``notes`` instead of exceptions; only request and
    response-decoding failures are absorbed, anything else is a bug and
    propagates (the ``Toolset`` turns it into an error result). A ``quiet``
    request counts like any other but leaves no note when it fails: it is
    for the current-position pass, which the search can do without.
    """

    def __init__(
        self,
        client: OpenAlex,
        *,
        author_fields: str = _AUTHOR_FIELDS,
        max_requests: int = _MAX_REQUESTS_PER_CALL,
    ):
        self._client = client
        self._lock = threading.Lock()  # requests run on pool threads
        self._author_fields = author_fields
        self._max_requests = max_requests
        self.requests = 0
        self.author_requests = 0
        self.notes: list[str] = []

    def _get(
        self, what: str, path: str, params: dict, *, quiet: bool = False
    ) -> dict | None:
        with self._lock:
            if self.requests >= self._max_requests:
                if not quiet:
                    self.notes.append(
                        f"OpenAlex {what} skipped: request limit reached."
                    )
                return None
            self.requests += 1
            if path == "authors":
                self.author_requests += 1
        try:
            response = self._client._get(path, filters=params)
        except (requests.RequestException, ValueError) as exc:
            if quiet:
                logger.info("find_people: OpenAlex %s failed: %s", what, _reason(exc))
                return None
            logger.info("find_people: OpenAlex %s failed: %s", what, exc)
            with self._lock:
                note = f"OpenAlex {what} failed; results may be incomplete."
                if note not in self.notes:
                    self.notes.append(note)
            return None
        return response if isinstance(response, dict) else {}

    def works(
        self,
        what: str,
        params: dict,
        *,
        fields: str = _WORK_FIELDS,
        quiet: bool = False,
    ) -> list[dict] | None:
        response = self._get(what, "works", {**params, "select": fields}, quiet=quiet)
        if response is None:
            return None
        return [w for w in response.get("results") or [] if isinstance(w, dict)]

    def position_people(self, query: dict | None) -> list[str] | None:
        """Bare ids of the authors the current-position ``query`` returns,
        those with the most matching papers first.

        ``None`` without a query (nothing is sent), when the request failed,
        or when OpenAlex refused the query (it turns down one it expects to
        be slow, ``query_too_slow``). Quiet: the search stands without this.
        """
        if query is None:
            return None
        response = self._get(
            "current-position query",
            "",  # query objects are sent to the API root
            {"oqo": _compact_json(query), "per-page": _POSITION_PEOPLE},
            quiet=True,
        )
        if response is None:
            return None
        groups = response.get("group_by")
        keys = [
            normalize_openalex_id(group.get("key")).upper()
            for group in (groups if isinstance(groups, list) else [])
            if isinstance(group, dict)
        ]
        # In OpenAlex's order, each author once.
        ids = [key for key in dict.fromkeys(keys) if _AUTHOR_ID.match(key)]
        return ids[:_POSITION_PEOPLE]

    def position_works(
        self, author_ids: list[str], filters: list[tuple[str, str]]
    ) -> list[dict]:
        """The works matching ``filters`` by any of ``author_ids``, with their
        scores: per ``_AUTHOR_BATCH`` authors, the ``_MAX_KEYWORD_WORKS`` most
        relevant. Quiet: a failed batch is only left out."""
        batches = [
            author_ids[i : i + _AUTHOR_BATCH]
            for i in range(0, len(author_ids), _AUTHOR_BATCH)
        ]
        if not batches:
            return []

        def fetch(batch: list[str]) -> list[dict] | None:
            return self.works(
                "current-position papers",
                {
                    "filter": _filter_param(
                        [*filters, ("authorships.author.id", "|".join(batch))]
                    ),
                    "per-page": _MAX_KEYWORD_WORKS,
                },
                fields=_SCORED_WORK_FIELDS,
                quiet=True,
            )

        with ThreadPoolExecutor(max_workers=len(batches)) as pool:
            fetched = list(pool.map(fetch, batches))
        return [work for works in fetched for work in works or []]

    def _author_batch(self, batch: list[str], extra: list | None = None) -> dict | None:
        id_filter = "openalex:" + "|".join(batch)
        return self._get(
            "author lookup",
            "authors",
            {
                "filter": ",".join([id_filter, _filter_param(extra)])
                if extra
                else id_filter,
                "per-page": len(batch),
                "select": self._author_fields,
            },
        )

    @staticmethod
    def _records(response: dict | None) -> dict[str, dict]:
        records: dict[str, dict] = {}
        for record in (response or {}).get("results") or []:
            if isinstance(record, dict):
                author_id = normalize_openalex_id(record.get("id")).upper()
                if author_id:
                    records[author_id] = record
        return records

    def filtered_authors(
        self, author_ids: list[str], filters: list[tuple[str, str]]
    ) -> dict[str, dict] | None:
        """Records of the people in one batch OpenAlex's ``filters`` let
        through; ``None`` when the request failed."""
        response = self._author_batch(author_ids, filters)
        return None if response is None else self._records(response)

    def authors(self, author_ids: list[str]) -> dict[str, dict]:
        """Author records by bare id; a failed batch leaves its people bare."""
        batches = [
            author_ids[i : i + _AUTHOR_BATCH]
            for i in range(0, len(author_ids), _AUTHOR_BATCH)
        ]
        if not batches:
            return {}
        with ThreadPoolExecutor(max_workers=len(batches)) as pool:
            responses = list(pool.map(self._author_batch, batches))
        records: dict[str, dict] = {}
        for response in responses:
            records.update(self._records(response))
        if any(response is None for response in responses):
            self.notes.append(
                "Some people lack current institution and metrics; their "
                "details come from the matching papers."
            )
        return records
