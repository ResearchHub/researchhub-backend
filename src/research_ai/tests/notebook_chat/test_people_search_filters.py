"""``find_people`` with a ``PeopleFilter`` (the recruiting search's filters)."""

import json
import threading
from unittest import TestCase
from unittest.mock import patch

import requests

from research_ai.services.notebook_chat import people_search_tools
from research_ai.services.notebook_chat.people_search_tools import (
    PeopleSearchToolset,
)
from research_ai.services.recruiting_chat.countries import COUNTRIES
from research_ai.services.recruiting_chat.filters import FilterCheck, SearchFilters
from research_ai.tests.notebook_chat.test_people_search_tools import (
    FakeOpenAlex,
    _authorship,
    _solo,
    _work,
)

YEAR = 2026


def _record(index, *, country="DE", kind="education", parent=None, years=None):
    """An OpenAlex author record for ``A<index>`` at institution ``I<index>``."""
    lineage = [f"https://openalex.org/I{index}"]
    if parent:
        lineage.append(f"https://openalex.org/{parent}")
    return {
        "id": f"https://openalex.org/A{index}",
        "display_name": f"Person{index} Placeholder",
        "orcid": None,
        "works_count": 40,
        "cited_by_count": 400,
        "summary_stats": {"h_index": 9},
        "last_known_institutions": [
            {
                "id": f"https://openalex.org/I{index}",
                "display_name": f"Institute {index}",
                "country_code": country,
                "type": kind,
                "lineage": lineage,
            }
        ],
        "counts_by_year": [
            {"year": year, "works_count": 2}
            for year in (years if years is not None else (2015, 2020, 2025))
        ],
    }


class PagedOpenAlex(FakeOpenAlex):
    """Keyword results by page, an author filter on country, and a clock.

    ``keyword_pages[n - 1]`` answers keyword page ``n``. The author lookup
    applies ``last_known_institutions.country_code`` as OpenAlex would and
    ignores its other filters, so the code's own check is what holds.
    Every request advances ``now`` by ``seconds_per_request``.
    """

    def __init__(self, *, keyword_pages=(), seconds_per_request=0.0, **kwargs):
        super().__init__(**kwargs)
        self.keyword_pages = [list(page) for page in keyword_pages]
        self.seconds_per_request = seconds_per_request
        self.now = 0.0

    def clock(self):
        return self.now

    def _get(self, path, filters=None):
        self.now += self.seconds_per_request
        filters = dict(filters or {})
        if path == "works" and "search.semantic" not in filters:
            self.calls.append((path, filters))
            page = int(filters.get("page", 1))
            pages = self.keyword_pages
            return {"results": pages[page - 1] if page <= len(pages) else []}
        if path == "authors":
            self.calls.append((path, filters))
            if self.fail["authors"]:
                raise requests.ConnectionError("authors unavailable")
            parts = filters["filter"].split(",")
            ids = parts[0].removeprefix("openalex:").split("|")
            countries = None
            for part in parts[1:]:
                key, _sep, value = part.partition(":")
                if key == "last_known_institutions.country_code":
                    countries = set(value.split("|"))
            records = [self.authors[i] for i in ids if i in self.authors]
            if countries is not None:
                records = [
                    r
                    for r in records
                    if any(
                        i["country_code"] in countries
                        for i in r["last_known_institutions"]
                    )
                ]
            return {"results": records}
        return super()._get(path, filters)

    def keyword_calls(self):
        return [
            params
            for path, params in self.calls
            if path == "works" and "search.semantic" not in params
        ]


def _page(start, size=200):
    return [_own_surname(index) for index in range(start, start + size)]


def _check(**filters):
    return FilterCheck(SearchFilters(**filters), year=YEAR)


def _toolset(client, check, **kwargs):
    return PeopleSearchToolset(
        oa_client=client,
        people_filter=lambda: check,
        author_fields=("counts_by_year",),
        clock=client.clock,
        **kwargs,
    )


def _find(client, check, **args):
    return _toolset(client, check).find_people(
        {"description": "spike sorting", "keywords": "spike sorting", **args}
    )


def _ids(result):
    return [person["openalex_id"] for person in result["people"]]


class UnfilteredRequestsTests(TestCase):
    def test_without_a_filter_the_requests_are_exactly_as_before(self):
        # Arrange
        semantic = [_solo(1), _solo(2)]
        authors = {"A1": _record(1), "A2": _record(2)}
        plain = FakeOpenAlex(semantic=semantic, keyword=[_solo(3)], authors=authors)
        unset = FakeOpenAlex(semantic=semantic, keyword=[_solo(3)], authors=authors)

        # Act
        PeopleSearchToolset(oa_client=plain).find_people(
            {"description": "spike sorting", "year_from": 2020}
        )
        PeopleSearchToolset(oa_client=unset, people_filter=lambda: None).find_people(
            {"description": "spike sorting", "year_from": 2020}
        )

        # Assert
        work_fields = (
            "id,doi,display_name,publication_year,type,primary_location,authorships"
        )
        expected = [
            (
                "works",
                {
                    "search.semantic": "spike sorting",
                    "filter": "type:article|review|preprint|book-chapter|"
                    "dissertation,publication_year:>2019",
                    "per-page": 50,
                    "select": work_fields,
                },
            ),
            (
                "works",
                {
                    "filter": "type:article|review|preprint|book-chapter|"
                    "dissertation,publication_year:>2019,"
                    "title_and_abstract.search:spike sorting",
                    "per-page": 50,
                    "select": work_fields,
                },
            ),
            (
                "authors",
                {
                    "filter": "openalex:A1|A3|A2",
                    "per-page": 3,
                    "select": "id,display_name,orcid,works_count,cited_by_count,"
                    "summary_stats,last_known_institutions",
                },
            ),
        ]
        sort = lambda calls: sorted(calls, key=repr)  # noqa: E731
        self.assertEqual(sort(plain.calls), sort(expected))
        self.assertEqual(sort(unset.calls), sort(expected))

    def test_extra_author_fields_only_widen_the_select(self):
        # Arrange
        client = FakeOpenAlex(semantic=[_solo(1)], authors={"A1": _record(1)})

        # Act
        PeopleSearchToolset(
            oa_client=client, author_fields=("counts_by_year",)
        ).find_people({"description": "spike sorting"})

        # Assert
        self.assertEqual(len(client.calls), 3)
        self.assertTrue(
            client.calls_to("authors")[0]["select"].endswith(
                "last_known_institutions,counts_by_year"
            )
        )


class SourceFilterTests(TestCase):
    def test_each_search_is_narrowed_where_openalex_allows(self):
        # Arrange
        client = PagedOpenAlex(
            semantic=[_solo(1)], keyword_pages=[[_solo(2)]], authors={}
        )
        check = _check(
            countries=("DE", "FR"),
            sectors=("industry",),
            institutions_include=(("I10", "Example University"),),
            institutions_exclude=(("I20", "Example Corp"), ("I21", "Other Corp")),
            published_within_years=3,
        )

        # Act
        _find(client, check, year_from=2020)

        # Assert: the works searches keep the model's year_from and take
        # neither "not from" nor "last published"; the author lookup takes
        # "not from".
        semantic = next(
            params for path, params in client.calls if "search.semantic" in params
        )
        self.assertEqual(
            semantic["filter"],
            "type:article|review|preprint|book-chapter|dissertation,"
            "publication_year:>2019,"
            "authorships.institutions.lineage:I10",
        )
        keyword = client.keyword_calls()[0]
        self.assertEqual(
            keyword["filter"],
            "type:article|review|preprint|book-chapter|dissertation,"
            "publication_year:>2019,"
            "authorships.institutions.country_code:DE|FR,"
            "authorships.institutions.type:company,"
            "authorships.institutions.lineage:I10,"
            "title_and_abstract.search:spike sorting",
        )
        self.assertEqual((keyword["per-page"], keyword["page"]), (200, 1))
        authors = client.calls_to("authors")[0]
        self.assertEqual(
            authors["filter"],
            "openalex:A1|A2,"
            "last_known_institutions.country_code:DE|FR,"
            "last_known_institutions.type:company,"
            "last_known_institutions.lineage:I10,"
            "last_known_institutions.lineage:!I20,"
            "last_known_institutions.lineage:!I21",
        )
        self.assertIn("counts_by_year", authors["select"])

    def test_not_from_and_last_published_never_narrow_the_works_searches(self):
        # Arrange: A1's matching paper is from 2008, but they still publish;
        # their co-author A2 works at the excluded organisation.
        work = _work(
            "W1",
            "Spike sorting, the early days",
            [
                _authorship("A1", "Person1 Placeholder", "first"),
                _authorship("A2", "Person2 Placeholder", "last"),
            ],
            year=2008,
        )
        client = PagedOpenAlex(
            semantic=[work],
            keyword_pages=[[work]],
            authors={
                "A1": _record(1, years=(2008, 2025)),
                "A2": _record(2, parent="I20", years=(2008, 2025)),
            },
        )
        check = _check(
            institutions_exclude=(("I20", "Example Corp"),), published_within_years=2
        )

        # Act
        result = _find(client, check)

        # Assert
        self.assertEqual(_ids(result), ["A1"])
        works_filters = [
            params["filter"] for path, params in client.calls if path == "works"
        ]
        for value in works_filters:
            self.assertNotIn("publication_year", value)
            self.assertNotIn("!I20", value)
        self.assertIn(
            "last_known_institutions.lineage:!I20",
            client.calls_to("authors")[0]["filter"],
        )

    def test_semantic_search_gets_no_country_type_or_unsupported_filter(self):
        # Arrange
        client = PagedOpenAlex(semantic=[_solo(1)], keyword_pages=[[]])
        check = _check(countries=("DE",), sectors=("academia",), experience=("0-5",))

        # Act
        _find(client, check)

        # Assert
        semantic = next(
            params for path, params in client.calls if "search.semantic" in params
        )
        self.assertEqual(
            semantic["filter"],
            "type:article|review|preprint|book-chapter|dissertation",
        )
        self.assertIn(
            "authorships.institutions.type:education|healthcare|facility|"
            "government|nonprofit",
            client.keyword_calls()[0]["filter"],
        )

    def test_all_three_sectors_is_no_sector_filter(self):
        # Arrange
        client = PagedOpenAlex(semantic=[_solo(1)], keyword_pages=[[]])
        check = _check(sectors=("academia", "industry", "other"))

        # Act
        _find(client, check)

        # Assert
        self.assertNotIn("type:company", client.keyword_calls()[0]["filter"])
        self.assertNotIn(".type:", client.calls_to("authors")[0]["filter"])


class VerificationTests(TestCase):
    def test_every_person_is_checked_against_their_own_record(self):
        # Arrange: the fake's author lookup ignores sector, and A2 is a
        # company researcher; A3 has no record at all.
        client = PagedOpenAlex(
            semantic=[_solo(1), _solo(2), _solo(3)],
            keyword_pages=[[]],
            authors={"A1": _record(1), "A2": _record(2, kind="company")},
        )

        # Act
        result = _find(client, _check(sectors=("academia",)))

        # Assert
        self.assertEqual(_ids(result), ["A1"])
        self.assertEqual(result["filters"], "academia only")

    def test_a_person_who_fails_any_filter_is_left_out(self):
        # Arrange
        client = PagedOpenAlex(
            semantic=[_solo(i) for i in range(1, 6)],
            keyword_pages=[[]],
            authors={
                "A1": _record(1),  # passes
                "A2": _record(2, country="US"),  # wrong country
                "A3": _record(3, years=(2010, 2015)),  # nothing recent
                "A4": _record(4, years=(1990, 2025)),  # 1990 is a stray: 1 year
                "A5": _record(5, years=()),  # no paper years at all
            },
        )
        check = _check(
            countries=("DE",), published_within_years=3, experience=("6-10", "11-15")
        )

        # Act
        result = _find(client, check)

        # Assert
        self.assertEqual(_ids(result), ["A1"])

    def test_a_failed_lookup_leaves_its_people_out(self):
        # Arrange
        client = PagedOpenAlex(
            semantic=[_solo(1)],
            keyword_pages=[[]],
            authors={"A1": _record(1)},
            fail_authors=True,
        )

        # Act
        result = _find(client, _check(countries=("DE",)))

        # Assert
        self.assertEqual(result["people"], [])
        self.assertIn("author lookup failed", " ".join(result["notes"]))

    def test_the_sink_gets_the_record_fields_the_filters_read(self):
        # Arrange
        kept = []
        affiliations = [{"institution": {"id": "I9"}, "years": [2010]}]
        client = PagedOpenAlex(
            semantic=[_solo(1)],
            keyword_pages=[[]],
            authors={"A1": {**_record(1), "affiliations": affiliations}},
        )
        toolset = _toolset(client, _check(countries=("DE",)), people_sink=kept.extend)

        # Act
        result = toolset.find_people({"description": "spike sorting"})

        # Assert
        self.assertNotIn("openalex_author", result["people"][0])
        self.assertEqual(
            kept[0]["openalex_author"]["last_known_institutions"][0]["type"],
            "education",
        )
        self.assertEqual(len(kept[0]["openalex_author"]["counts_by_year"]), 3)
        self.assertEqual(kept[0]["openalex_author"]["affiliations"], affiliations)


class PagingTests(TestCase):
    def _pages(self, passing_per_page, pages=12):
        """``pages`` keyword pages of 200 solo works; on each, the first
        ``passing_per_page`` authors work in Germany, the rest in the US."""
        keyword_pages, authors = [], {}
        for number in range(pages):
            start = 1000 + number * 200
            keyword_pages.append(_page(start))
            for offset in range(200):
                index = start + offset
                country = "DE" if offset < passing_per_page else "US"
                authors[f"A{index}"] = _record(index, country=country)
        return keyword_pages, authors

    def test_pages_until_enough_people_pass(self):
        # Arrange: three people pass per page; five are wanted.
        pages, authors = self._pages(3)
        client = PagedOpenAlex(keyword_pages=pages, authors=authors)

        # Act
        result = _find(client, _check(countries=("DE",)), max_people=5)

        # Assert
        self.assertEqual(len(result["people"]), 5)
        self.assertEqual([c["page"] for c in client.keyword_calls()], [1, 2])
        self.assertNotIn(
            "Fewer people", " ".join(result.get("notes", [])), result.get("notes")
        )
        countries = {person["country"] for person in result["people"]}
        self.assertEqual(countries, {"DE"})

    def test_stops_at_ten_pages(self):
        # Arrange: nobody passes.
        pages, authors = self._pages(0)
        client = PagedOpenAlex(keyword_pages=pages, authors=authors)

        # Act
        result = _find(client, _check(countries=("DE",)))

        # Assert
        self.assertEqual(
            [c["page"] for c in client.keyword_calls()], list(range(1, 11))
        )
        self.assertEqual(result["people"], [])
        notes = " ".join(result["notes"])
        self.assertIn("The filter that ruled out the most people: location", notes)

    def test_stops_after_twenty_seconds(self):
        # Arrange: each request takes two seconds; nobody passes.
        pages, authors = self._pages(0)
        client = PagedOpenAlex(
            keyword_pages=pages, authors=authors, seconds_per_request=2.0
        )

        # Act
        _find(client, _check(countries=("DE",)))

        # Assert: page 1 and its lookups run, then paging stops at the limit.
        pages_read = len(client.keyword_calls())
        self.assertGreater(pages_read, 1)
        self.assertLess(pages_read, 10)
        self.assertLessEqual(client.now, 20.0 + 2 * 2.0)

    def test_stops_when_the_keyword_search_runs_out(self):
        # Arrange: one short page.
        client = PagedOpenAlex(
            keyword_pages=[[_solo(1), _solo(2)]],
            authors={"A1": _record(1), "A2": _record(2, country="US")},
        )

        # Act
        result = _find(client, _check(countries=("DE",)))

        # Assert
        self.assertEqual(len(client.keyword_calls()), 1)
        self.assertEqual(_ids(result), ["A1"])
        self.assertIn("Fewer people than asked", " ".join(result["notes"]))

    def test_a_short_list_names_the_tightest_filter_without_counts(self):
        # Arrange: every author is in Germany, but none published recently.
        client = PagedOpenAlex(
            keyword_pages=[[_solo(1), _solo(2)]],
            authors={
                "A1": _record(1, years=(2000, 2010)),
                "A2": _record(2, years=(2001, 2011)),
            },
        )

        # Act
        result = _find(client, _check(countries=("DE",), published_within_years=2))

        # Assert
        note = result["notes"][-1]
        self.assertIn("ruled out the most people: last published", note)
        self.assertNotIn("2 people", note)

    def test_people_are_returned_in_rank_order(self):
        # Arrange: A2 leads two matching works, A1 one.
        works = [
            _work("W1", "One", [_authorship("A1", "Person1 Placeholder", "first")]),
            _work("W2", "Two", [_authorship("A2", "Person2 Placeholder", "first")]),
            _work("W3", "Three", [_authorship("A2", "Person2 Placeholder", "last")]),
        ]
        client = PagedOpenAlex(
            keyword_pages=[works], authors={"A1": _record(1), "A2": _record(2)}
        )

        # Act
        result = _find(client, _check(countries=("DE",)))

        # Assert
        self.assertEqual(_ids(result), ["A2", "A1"])


class PoolSizeTests(TestCase):
    def test_the_staff_assistant_still_gets_pool_sizes(self):
        # Arrange
        client = FakeOpenAlex(semantic=[_solo(1)])

        # Act
        result = PeopleSearchToolset(oa_client=client).find_people(
            {"description": "spike sorting"}
        )

        # Assert
        self.assertEqual((result["works_matched"], result["people_found"]), (1, 1))
        self.assertTrue(any("at most 50 papers" in n for n in result["notes"]))

    def test_without_pool_sizes_no_result_or_note_counts_people_or_papers(self):
        # Arrange: keyword search finds nothing, so the semantic-only note shows.
        unfiltered = FakeOpenAlex(semantic=[_solo(1)])
        filtered = PagedOpenAlex(
            semantic=[_solo(1), _solo(2)],
            keyword_pages=[[]],
            authors={"A1": _record(1), "A2": _record(2, country="US")},
        )

        # Act
        results = [
            PeopleSearchToolset(
                oa_client=unfiltered, report_pool_size=False
            ).find_people({"description": "spike sorting"}),
            _toolset(
                filtered, _check(countries=("DE",)), report_pool_size=False
            ).find_people({"description": "spike sorting"}),
        ]

        # Assert
        for result in results:
            with self.subTest(filtered="filters" in result):
                self.assertNotIn("works_matched", result)
                self.assertNotIn("people_found", result)
                self.assertTrue(result["notes"])
                for note in result["notes"]:
                    self.assertNotRegex(note, r"\d")


class PositionOpenAlex(PagedOpenAlex):
    """A ``PagedOpenAlex`` that also answers the current-position pass.

    ``position`` is the author ids the grouped query returns, best first, or
    an exception it raises; with ``position_gate`` the query waits on that
    event before answering (a slow query). ``position_papers`` are the works
    the fetch of those authors' matching papers picks from, by author id.
    """

    def __init__(self, *, position=(), position_papers=(), position_gate=None, **kw):
        super().__init__(**kw)
        self.position = position
        self.position_papers = list(position_papers)
        self.position_gate = position_gate

    def _get(self, path, filters=None):
        filters = dict(filters or {})
        if path == "":
            self.calls.append((path, filters))
            if self.position_gate is not None:
                self.position_gate.wait(timeout=10)
            if isinstance(self.position, Exception):
                raise self.position
            return {
                "group_by": [
                    {"key": f"https://openalex.org/{author_id}", "count": 1}
                    for author_id in self.position
                ]
            }
        if path == "works" and "authorships.author.id:" in filters.get("filter", ""):
            self.calls.append((path, filters))
            ids = set(
                filters["filter"].rsplit("authorships.author.id:", 1)[1].split("|")
            )
            return {
                "results": [
                    work
                    for work in self.position_papers
                    if ids
                    & {
                        a["author"]["id"].rsplit("/", 1)[-1]
                        for a in work["authorships"]
                    }
                ]
            }
        return super()._get(path, filters)

    def position_queries(self):
        return [json.loads(params["oqo"]) for params in self.calls_to("")]

    def paper_calls(self):
        return [p for p in super().keyword_calls() if "author.id:" in p["filter"]]

    def keyword_calls(self):
        return [p for p in super().keyword_calls() if "author.id:" not in p["filter"]]


class _BeforeThePass(FilterCheck):
    """The filters as the search applied them before the pass existed."""

    def author_conditions(self):
        return None


def _scored(index, score):
    """``_solo(index)`` as a keyword search returns it, with its score."""
    return {**_solo(index), "relevance_score": score}


def _own_surname(index, score=None):
    """A solo work whose author has a surname nobody shares, so a search over
    thousands of people does not weigh each against every other as a
    possible split profile."""
    letters = "".join(chr(ord("a") + int(digit)) for digit in str(index))
    work = _work(
        f"W{index}",
        f"Paper {index}",
        [_authorship(f"A{index}", f"Person Placeholder{letters}", "first")],
    )
    return work if score is None else {**work, "relevance_score": score}


def _refusal(body=None):
    """OpenAlex turning the query down; ``body`` replaces its usual answer."""
    response = requests.Response()
    response.status_code = 400
    response._content = (
        body
        or json.dumps(
            {"validation": {"valid": False, "errors": [{"type": "query_too_slow"}]}}
        ).encode()
    )
    return requests.HTTPError("400 Client Error", response=response)


TYPES = "type:article|review|preprint|book-chapter|dissertation"


class CurrentPositionPassTests(TestCase):
    def _client(self, **kwargs):
        """A1 and A2 match by keyword; A3 is only found by the pass."""
        defaults = {
            "keyword_pages": [[_scored(1, 9.0), _scored(2, 3.0)]],
            "authors": {f"A{i}": _record(i) for i in (1, 2, 3)},
            "position": ["A3"],
            "position_papers": [_scored(3, 6.0)],
        }
        return PositionOpenAlex(**{**defaults, **kwargs})

    def test_the_query_carries_each_position_filter_and_no_other(self):
        # Arrange
        client = self._client()
        check = _check(
            countries=("DE", "FR"),
            sectors=("industry",),
            institutions_include=(("I10", "Example University"),),
            institutions_exclude=(("I20", "Example Corp"),),
            published_within_years=3,
            experience=("0-5",),
        )

        # Act
        _find(client, check, year_from=2020)

        # Assert: the keyword search's works, grouped by author, kept where
        # the author's current institutions meet location, sector and
        # "only at"; nothing for "not from", "last published" or experience.
        (params,) = client.calls_to("")
        self.assertEqual(params["per-page"], 200)
        self.assertEqual(
            json.loads(params["oqo"]),
            {
                "get_rows": "works",
                "filter_rows": [
                    {
                        "column_id": "title_and_abstract.search",
                        "value": "spike sorting",
                        "operator": "has",
                    },
                    {
                        "join": "or",
                        "filters": [
                            {"column_id": "type", "value": kind}
                            for kind in TYPES.removeprefix("type:").split("|")
                        ],
                    },
                    {"column_id": "publication_year", "value": 2019, "operator": ">"},
                ],
                "group_by": [
                    {
                        "column_id": "authorships.author.id",
                        "where": {
                            "join": "and",
                            "filters": [
                                {
                                    "join": "or",
                                    "filters": [
                                        {
                                            "column_id": "last_known_institutions."
                                            "country_code",
                                            "value": "DE",
                                        },
                                        {
                                            "column_id": "last_known_institutions."
                                            "country_code",
                                            "value": "FR",
                                        },
                                    ],
                                },
                                {
                                    "column_id": "last_known_institutions.type",
                                    "value": "company",
                                },
                                {
                                    "column_id": "last_known_institutions.lineage",
                                    "value": "I10",
                                },
                            ],
                        },
                    }
                ],
                "calculate": [{"measure": "count"}],
            },
        )
        self.assertNotIn("I20", params["oqo"])

    def test_not_from_and_last_published_alone_run_no_pass(self):
        # Arrange
        client = self._client()
        check = _check(
            institutions_exclude=(("I20", "Example Corp"),),
            published_within_years=3,
            experience=("6-10", "11-15"),
        )

        # Act
        result = _find(client, check)

        # Assert: no query, no paper fetch, and the keyword search as before.
        self.assertEqual(client.calls_to(""), [])
        self.assertEqual(client.paper_calls(), [])
        self.assertNotIn("relevance_score", client.keyword_calls()[0]["select"])
        self.assertEqual(_ids(result), ["A1", "A2"])

    def test_a_person_found_only_by_the_pass_is_returned_in_score_order(self):
        # Arrange: A3's paper scores between A1's and A2's.
        client = self._client()

        # Act
        result = _find(client, _check(countries=("DE",)), year_from=2020, max_people=3)

        # Assert
        self.assertEqual(_ids(result), ["A1", "A3", "A2"])
        found = result["people"][1]
        self.assertEqual(found["matched_works_count"], 1)
        self.assertEqual(found["matched_works"][0]["title"], "Paper 3")
        self.assertEqual(found["institution"], "Institute 3")
        self.assertNotIn("notes", result)
        (papers,) = client.paper_calls()
        self.assertEqual(
            papers["filter"],
            f"{TYPES},publication_year:>2019,"
            "title_and_abstract.search:spike sorting,"
            "authorships.author.id:A3",
        )
        self.assertEqual(papers["per-page"], 200)
        self.assertTrue(papers["select"].endswith(",relevance_score"))
        self.assertTrue(
            client.keyword_calls()[0]["select"].endswith(",relevance_score")
        )

    def test_a_paper_both_searches_return_counts_once(self):
        # Arrange: the pass also returns A1 and the paper already found.
        client = self._client(
            position=["A1", "A3"],
            position_papers=[_scored(1, 9.0), _scored(3, 6.0)],
        )

        # Act
        result = _find(client, _check(countries=("DE",)))

        # Assert
        self.assertEqual(_ids(result), ["A1", "A3", "A2"])
        self.assertEqual(result["people"][0]["matched_works_count"], 1)

    def test_a_person_from_the_pass_who_fails_the_check_in_code_is_left_out(self):
        # Arrange: OpenAlex returns A3 for "academia in Germany", and the
        # fake's author lookup lets them through, but their one current
        # institution is a company.
        authors = {"A1": _record(1), "A2": _record(2), "A3": _record(3, kind="company")}
        client = self._client(authors=authors)

        # Act
        result = _find(client, _check(countries=("DE",), sectors=("academia",)))

        # Assert
        self.assertEqual(len(client.paper_calls()), 1)
        self.assertEqual(_ids(result), ["A1", "A2"])

    def test_a_refused_or_failed_query_changes_nothing(self):
        # Arrange
        check = _check(countries=("DE",))
        before = _find(self._client(), _BeforeThePass(check.filters, year=YEAR))
        failures = {
            "refused": _refusal(),
            "refused without a readable reason": _refusal(b"<html>Bad Request</html>"),
            "failed": requests.ConnectionError("unavailable"),
            "timed out": requests.Timeout("too slow"),
        }

        for name, failure in failures.items():
            with self.subTest(name):
                client = self._client(position=failure)

                # Act
                result = _find(client, check)

                # Assert: the same people and notes as without the pass.
                self.assertEqual(result, before)
                self.assertEqual(len(client.calls_to("")), 1)
                self.assertEqual(client.paper_calls(), [])

    def test_a_query_slower_than_the_wait_changes_nothing(self):
        # Arrange: the query answers only once the test lets it.
        gate = threading.Event()
        self.addCleanup(gate.set)
        check = _check(countries=("DE",))
        before = _find(self._client(), _BeforeThePass(check.filters, year=YEAR))
        client = self._client(position_gate=gate)

        # Act
        with patch.object(people_search_tools, "_POSITION_PASS_SECONDS", 0.05):
            result = _find(client, check)

        # Assert: the search finished while the query was still out.
        self.assertFalse(gate.is_set())
        self.assertEqual(result, before)
        self.assertEqual(client.paper_calls(), [])

    def test_a_failed_paper_fetch_changes_nothing(self):
        # Arrange: the query answers, but its people's papers cannot be read.
        check = _check(countries=("DE",))
        before = _find(self._client(), _BeforeThePass(check.filters, year=YEAR))
        client = self._client(position_papers=[])

        # Act
        with patch.object(
            client,
            "_get",
            side_effect=lambda path, filters=None: (
                (_ for _ in ()).throw(requests.ConnectionError("unavailable"))
                if "author.id:" in (filters or {}).get("filter", "")
                else PositionOpenAlex._get(client, path, filters)
            ),
        ):
            result = _find(client, check)

        # Assert
        self.assertEqual(result, before)

    def test_when_both_searches_fail_the_error_is_as_before(self):
        # Arrange: the pass would answer, but no works search does.
        client = self._client()

        def get(path, filters=None):
            if path == "works":
                raise requests.ConnectionError("works unavailable")
            return PositionOpenAlex._get(client, path, filters)

        # Act
        with patch.object(client, "_get", side_effect=get):
            result = _find(client, _check(countries=("DE",)))

        # Assert
        self.assertEqual(result["error"], "OpenAlex search failed; try again shortly.")
        self.assertEqual(
            sorted(result["notes"]),
            [
                "OpenAlex keyword search failed; results may be incomplete.",
                "OpenAlex semantic search failed; results may be incomplete.",
            ],
        )
        self.assertEqual(client.calls_to("authors"), [])

    def test_out_of_requests_the_pass_stops_without_a_note(self):
        # Arrange: room for the query and the two searches, nothing more.
        client = self._client()

        # Act
        with patch.object(people_search_tools, "_MAX_FILTERED_REQUESTS", 3):
            result = _find(client, _check(countries=("DE",)))

        # Assert: the papers are not fetched and nothing says so; the author
        # lookup, which the search needs, does say so.
        self.assertEqual(len(client.calls_to("")), 1)
        self.assertEqual(client.paper_calls(), [])
        self.assertEqual(client.calls_to("authors"), [])
        self.assertIn(
            "OpenAlex author lookup skipped: request limit reached.", result["notes"]
        )
        self.assertNotIn("current-position", " ".join(result["notes"]))

    def test_a_filter_too_long_for_one_request_runs_no_pass(self):
        # Arrange: every country there is.
        client = self._client()

        # Act
        result = _find(client, _check(countries=tuple(COUNTRIES)))

        # Assert
        self.assertEqual(client.calls_to(""), [])
        self.assertEqual(_ids(result), ["A1", "A2"])

    def test_the_request_ceilings_hold_with_the_pass(self):
        # Arrange: twelve full keyword pages and 250 people from the pass,
        # all of them in the US, so nobody passes and the search runs on.
        keyword_pages, authors = [], {}
        for number in range(12):
            start = 1000 + number * 200
            keyword_pages.append(
                [_own_surname(index) for index in range(start, start + 200)]
            )
        position = [f"A{index}" for index in range(5000, 5250)]
        papers = [_own_surname(index, 1.0) for index in range(5000, 5250)]
        for index in [*range(1000, 3400), *range(5000, 5250)]:
            authors[f"A{index}"] = _record(index, country="US")
        client = PositionOpenAlex(
            keyword_pages=keyword_pages,
            authors=authors,
            position=position,
            position_papers=papers,
        )

        # Act
        result = _find(client, _check(countries=("DE",)))

        # Assert: one query, the papers of its first 200 people in two
        # requests, and the search's own ceilings as before.
        self.assertEqual(result["people"], [])
        self.assertEqual(len(client.calls_to("")), 1)
        batches = [
            call["filter"].rsplit("author.id:", 1)[1].split("|")
            for call in client.paper_calls()
        ]
        self.assertEqual(sorted(map(len, batches)), [100, 100])
        self.assertEqual({i for batch in batches for i in batch}, set(position[:200]))
        self.assertEqual(len(client.keyword_calls()), 10)
        self.assertLessEqual(len(client.calls_to("authors")), 30)
        self.assertLessEqual(len(client.calls), 1 + 10 + 30 + 3)
        self.assertNotIn("request limit", " ".join(result["notes"]))
