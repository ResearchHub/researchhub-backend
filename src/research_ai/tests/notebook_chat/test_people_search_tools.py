import json
from unittest import TestCase
from unittest.mock import Mock

import requests

from research_ai.services.agent import Toolset
from research_ai.services.notebook_chat.people_search_tools import (
    FIND_PEOPLE,
    MAX_PEOPLE,
    PeopleSearchToolset,
)
from research_ai.services.notebook_chat.toolset import compose_notebook_toolset


def _authorship(
    author_id,
    name,
    position="middle",
    *,
    corresponding=False,
    orcid=None,
    institution=None,
):
    institutions = []
    if institution:
        institutions.append(
            {
                "id": f"https://openalex.org/{institution[0]}",
                "display_name": institution[1],
                "country_code": institution[2],
            }
        )
    return {
        "author_position": position,
        "author": {
            "id": f"https://openalex.org/{author_id}",
            "display_name": name,
            "orcid": f"https://orcid.org/{orcid}" if orcid else None,
        },
        "is_corresponding": corresponding,
        "institutions": institutions,
    }


def _work(work_id, title, authorships, *, year=2024, doi=None):
    return {
        "id": f"https://openalex.org/{work_id}",
        "doi": doi,
        "display_name": title,
        "publication_year": year,
        "type": "article",
        "primary_location": {"source": {"display_name": "Journal of Tests"}},
        "authorships": authorships,
    }


def _solo(index):
    """A single-author work by author ``A<index>``."""
    return _work(
        f"W{index}",
        f"Paper {index}",
        [_authorship(f"A{index}", f"Person{index} Placeholder", "first")],
    )


class FakeOpenAlex:
    """Routes ``_get`` calls the way OpenAlex would answer them.

    ``semantic`` and ``keyword`` are the work rankings; ``authors`` maps bare
    author ids to author records. A value of ``fail_*`` makes that request
    raise a request error.
    """

    def __init__(
        self,
        semantic=(),
        keyword=(),
        authors=None,
        *,
        fail_semantic=False,
        fail_keyword=False,
        fail_authors=False,
    ):
        self.semantic = list(semantic)
        self.keyword = list(keyword)
        self.authors = authors or {}
        self.fail = {
            "semantic": fail_semantic,
            "keyword": fail_keyword,
            "authors": fail_authors,
        }
        self.calls = []

    def _get(self, path, filters=None):
        filters = dict(filters or {})
        self.calls.append((path, filters))
        if path == "authors":
            kind = "authors"
        elif "search.semantic" in filters:
            kind = "semantic"
        else:
            kind = "keyword"
        if self.fail[kind]:
            raise requests.ConnectionError(f"{kind} unavailable")
        if kind == "authors":
            ids = filters["filter"].removeprefix("openalex:").split("|")
            return {"results": [self.authors[i] for i in ids if i in self.authors]}
        return {"results": getattr(self, kind)}

    def calls_to(self, path):
        return [params for called, params in self.calls if called == path]


def _find(client, **args):
    toolset = PeopleSearchToolset(oa_client=client)
    return toolset.find_people({"description": "spike sorting", **args})


def _ids(result):
    return [person["openalex_id"] for person in result["people"]]


class FindPeopleRankingTests(TestCase):
    def test_groups_works_by_author_and_ranks_repeat_authors_first(self):
        # Arrange: B leads the top work, A leads the next two.
        client = FakeOpenAlex(
            semantic=[
                _work(
                    "W1", "Top paper", [_authorship("A2", "Bea Placeholder", "first")]
                ),
                _work("W2", "Second", [_authorship("A1", "Ash Placeholder", "first")]),
                _work("W3", "Third", [_authorship("A1", "Ash Placeholder", "last")]),
            ]
        )

        # Act
        result = _find(client)

        # Assert
        self.assertEqual(_ids(result), ["A1", "A2"])
        ash = result["people"][0]
        self.assertEqual(ash["matched_works_count"], 2)
        self.assertEqual(
            [work["title"] for work in ash["matched_works"]], ["Second", "Third"]
        )
        self.assertEqual(ash["rank"], 1)

    def test_lead_and_corresponding_authors_outrank_middle_authors(self):
        # Arrange
        client = FakeOpenAlex(
            semantic=[
                _work(
                    "W1",
                    "Paper",
                    [
                        _authorship("A1", "First Placeholder", "first"),
                        _authorship("A2", "Middle Placeholder", "middle"),
                        _authorship(
                            "A3", "Contact Placeholder", "middle", corresponding=True
                        ),
                        _authorship("A4", "Last Placeholder", "last"),
                    ],
                )
            ]
        )

        # Act
        result = _find(client)

        # Assert
        scores = {p["openalex_id"]: p["score"] for p in result["people"]}
        self.assertEqual(scores["A1"], scores["A3"])
        self.assertEqual(scores["A1"], scores["A4"])
        self.assertLess(scores["A2"], scores["A1"])
        self.assertEqual(_ids(result)[-1], "A2")
        contact = next(p for p in result["people"] if p["openalex_id"] == "A3")
        self.assertTrue(contact["matched_works"][0]["corresponding"])

    def test_consortium_paper_credits_only_its_lead_authors(self):
        # Arrange: 30 authors, of whom only first and last earn credit.
        authorships = [_authorship("A0", "Lead Placeholder", "first")]
        authorships += [
            _authorship(f"A{i}", f"Member{i} Placeholder") for i in range(1, 29)
        ]
        authorships.append(_authorship("A29", "Senior Placeholder", "last"))
        client = FakeOpenAlex(semantic=[_work("W1", "Consortium", authorships)])

        # Act
        result = _find(client)

        # Assert
        self.assertEqual(_ids(result), ["A0", "A29"])
        self.assertEqual(result["people_found"], 2)
        self.assertEqual(result["people"][0]["matched_works"][0]["author_count"], 30)

    def test_keyword_and_semantic_agreement_ranks_a_work_higher(self):
        # Arrange: W2 is second in semantic but also found by keyword.
        w1 = _work(
            "W1", "Only semantic", [_authorship("A1", "Ash Placeholder", "first")]
        )
        w2 = _work("W2", "Both", [_authorship("A2", "Bea Placeholder", "first")])
        client = FakeOpenAlex(semantic=[w1, w2], keyword=[w2])

        # Act
        result = _find(client)

        # Assert
        self.assertEqual(_ids(result), ["A2", "A1"])
        self.assertEqual(result["works_matched"], 2)


class FindPeopleDedupeTests(TestCase):
    def test_person_on_both_rankings_and_twice_on_a_work_appears_once(self):
        # Arrange
        work = _work(
            "W1",
            "Paper",
            [
                _authorship("A1", "Ash Placeholder", "first"),
                _authorship("A1", "Ash Placeholder", "last"),
            ],
        )
        client = FakeOpenAlex(semantic=[work], keyword=[work])

        # Act
        result = _find(client)

        # Assert
        self.assertEqual(_ids(result), ["A1"])
        self.assertEqual(result["people"][0]["matched_works_count"], 1)

    def test_preprint_and_published_version_count_once(self):
        # Arrange
        client = FakeOpenAlex(
            semantic=[
                _work("W1", "Same Title", [_authorship("A1", "Ash P", "first")]),
                _work("W2", "Same title.", [_authorship("A1", "Ash P", "first")]),
            ]
        )

        # Act
        result = _find(client)

        # Assert
        self.assertEqual(result["people"][0]["matched_works_count"], 1)

    def test_author_ids_sharing_an_orcid_are_one_person(self):
        # Arrange
        orcid = "0000-0000-0000-0001"
        client = FakeOpenAlex(
            semantic=[
                _work("W1", "One", [_authorship("A1", "Ash P", "first", orcid=orcid)]),
                _work("W2", "Two", [_authorship("A9", "Ash P", "last", orcid=orcid)]),
            ]
        )

        # Act
        result = _find(client)

        # Assert
        self.assertEqual(_ids(result), ["A1"])
        self.assertEqual(result["people"][0]["matched_works_count"], 2)
        self.assertEqual(result["people"][0]["orcid"], "0000-0000-0000-0001")

    def test_split_profiles_with_a_shared_coauthor_are_merged(self):
        # Arrange: "R. Q. Placeholder" and "RQ Placeholder" both wrote with A5.
        client = FakeOpenAlex(
            semantic=[
                _work(
                    "W1",
                    "One",
                    [
                        _authorship("A1", "R. Quinn Placeholder", "last"),
                        _authorship("A5", "Co Author", "first"),
                    ],
                ),
                _work(
                    "W2",
                    "Two",
                    [
                        _authorship("A2", "RQ Placeholder", "last"),
                        _authorship("A5", "Co Author", "first"),
                    ],
                ),
            ]
        )

        # Act
        result = _find(client)

        # Assert
        quinn = next(p for p in result["people"] if p["openalex_id"] == "A1")
        self.assertNotIn("A2", _ids(result))
        self.assertEqual(quinn["merged_openalex_ids"], ["A2"])
        self.assertEqual(quinn["matched_works_count"], 2)

    def test_same_initials_at_unrelated_institutions_stay_two_people(self):
        # Arrange
        client = FakeOpenAlex(
            semantic=[
                _work(
                    "W1",
                    "One",
                    [
                        _authorship(
                            "A1",
                            "Chen Placeholder",
                            "first",
                            institution=("I1", "U1", "US"),
                        )
                    ],
                ),
                _work(
                    "W2",
                    "Two",
                    [
                        _authorship(
                            "A2",
                            "C. Y. Placeholder",
                            "first",
                            institution=("I2", "U2", "CN"),
                        )
                    ],
                ),
            ]
        )

        # Act
        result = _find(client)

        # Assert
        self.assertEqual(_ids(result), ["A1", "A2"])

    def _two_at_one_institution(self, name_1, name_2):
        institution = ("I1", "Uni", "US")
        return FakeOpenAlex(
            semantic=[
                _work(
                    "W1",
                    "One",
                    [_authorship("A1", name_1, "first", institution=institution)],
                ),
                _work(
                    "W2",
                    "Two",
                    [_authorship("A2", name_2, "first", institution=institution)],
                ),
            ]
        )

    def test_different_spelled_out_given_names_stay_two_people(self):
        # Arrange: same initial and surname, but the given names differ.
        client = self._two_at_one_institution("Yang Placeholder", "Yan Placeholder")

        # Act
        result = _find(client)

        # Assert
        self.assertEqual(_ids(result), ["A1", "A2"])

    def test_initial_only_profile_absorbs_one_full_name_not_two(self):
        # Arrange: "A. Placeholder" ranks first, ahead of two full names that
        # each match it but not each other, all at one institution.
        institution = ("I1", "Uni", "US")
        client = FakeOpenAlex(
            semantic=[
                _work(
                    f"W{index}",
                    f"Paper {index}",
                    [_authorship(author_id, name, "first", institution=institution)],
                )
                for index, (author_id, name) in enumerate(
                    [
                        ("A1", "A. Placeholder"),
                        ("A2", "Ash Placeholder"),
                        ("A3", "Avery Placeholder"),
                    ],
                    start=1,
                )
            ]
        )

        # Act
        result = _find(client)

        # Assert
        self.assertEqual(_ids(result), ["A1", "A3"])
        self.assertEqual(result["people"][0]["merged_openalex_ids"], ["A2"])
        self.assertNotIn("merged_openalex_ids", result["people"][1])

    def test_name_without_a_given_part_is_never_merged(self):
        # Arrange
        client = self._two_at_one_institution("Ash Placeholder", "Placeholder")

        # Act
        result = _find(client)

        # Assert
        self.assertEqual(_ids(result), ["A1", "A2"])

    def test_coauthors_with_compatible_names_on_one_paper_stay_two_people(self):
        # Arrange: one paper lists both names at one institution.
        institution = ("I1", "Uni", "US")
        client = FakeOpenAlex(
            semantic=[
                _work(
                    "W1",
                    "One",
                    [
                        _authorship(
                            "A1", "Ash Placeholder", "first", institution=institution
                        ),
                        _authorship(
                            "A2", "A. Placeholder", "last", institution=institution
                        ),
                    ],
                )
            ]
        )

        # Act
        result = _find(client)

        # Assert
        self.assertEqual(_ids(result), ["A1", "A2"])
        self.assertNotIn("merged_openalex_ids", result["people"][0])

    def test_coauthors_sharing_a_third_coauthor_stay_two_people(self):
        # Arrange: A1 and A2 wrote W1 together with A5; A2 also leads W2.
        client = FakeOpenAlex(
            semantic=[
                _work(
                    "W1",
                    "One",
                    [
                        _authorship("A1", "Ash Placeholder", "first"),
                        _authorship("A5", "Co Author", "middle"),
                        _authorship("A2", "A. Placeholder", "last"),
                    ],
                ),
                _work(
                    "W2",
                    "Two",
                    [
                        _authorship("A2", "A. Placeholder", "first"),
                        _authorship("A5", "Co Author", "last"),
                    ],
                ),
            ]
        )

        # Act
        result = _find(client)

        # Assert
        self.assertIn("A1", _ids(result))
        self.assertIn("A2", _ids(result))
        self.assertFalse(any("merged_openalex_ids" in p for p in result["people"]))

    def test_split_profiles_with_different_orcids_stay_two_people(self):
        # Arrange
        institution = ("I1", "Uni", "US")
        client = FakeOpenAlex(
            semantic=[
                _work(
                    "W1",
                    "One",
                    [
                        _authorship(
                            "A1",
                            "Ash Placeholder",
                            "first",
                            orcid="0000-0000-0000-0001",
                            institution=institution,
                        )
                    ],
                ),
                _work(
                    "W2",
                    "Two",
                    [
                        _authorship(
                            "A2",
                            "Ash Placeholder",
                            "first",
                            orcid="0000-0000-0000-0002",
                            institution=institution,
                        )
                    ],
                ),
            ]
        )

        # Act
        result = _find(client)

        # Assert
        self.assertEqual(_ids(result), ["A1", "A2"])


class FindPeopleBoundsTests(TestCase):
    def test_defaults_to_25_people(self):
        # Arrange
        client = FakeOpenAlex(semantic=[_solo(i) for i in range(40)])

        # Act
        result = _find(client)

        # Assert
        self.assertEqual(len(result["people"]), 25)
        self.assertEqual(result["people_found"], 40)

    def test_caps_people_at_the_maximum_in_one_author_lookup(self):
        # Arrange
        client = FakeOpenAlex(semantic=[_solo(i) for i in range(150)])

        # Act
        result = _find(client, max_people=500)

        # Assert
        self.assertEqual(len(result["people"]), MAX_PEOPLE)
        (lookup,) = client.calls_to("authors")
        self.assertEqual(len(lookup["filter"].split("|")), MAX_PEOPLE)
        self.assertLessEqual(len(client.calls), 3)

    def test_returns_the_requested_number_and_enriches_only_those(self):
        # Arrange
        client = FakeOpenAlex(semantic=[_solo(i) for i in range(10)])

        # Act
        result = _find(client, max_people=3)

        # Assert
        self.assertEqual(_ids(result), ["A0", "A1", "A2"])
        (lookup,) = client.calls_to("authors")
        self.assertEqual(lookup["filter"], "openalex:A0|A1|A2")

    def test_large_result_stays_under_the_byte_budget(self):
        # Arrange: 100 people with three long-titled works each.
        long = "x" * 400
        works = [
            _work(
                f"W{i}-{j}",
                f"{long} {i} {j}",
                [_authorship(f"A{i}", f"Person{i} Placeholder", "first")],
            )
            for i in range(MAX_PEOPLE)
            for j in range(3)
        ]
        for work in works:
            work["primary_location"]["source"]["display_name"] = long
        client = FakeOpenAlex(semantic=works)

        # Act
        result = _find(client, max_people=MAX_PEOPLE)

        # Assert
        self.assertLess(len(json.dumps(result).encode("utf-8")), 100 * 1024)
        self.assertEqual(len(result["people"]), MAX_PEOPLE)
        self.assertEqual(result["people"][0]["matched_works_count"], 3)
        self.assertLess(len(result["people"][0]["matched_works"]), 3)

    def test_per_turn_call_budget(self):
        # Arrange
        client = FakeOpenAlex(semantic=[_solo(1)])
        toolset = PeopleSearchToolset(oa_client=client, max_calls=1)
        toolset.find_people({"description": "spike sorting"})
        requests_before = len(client.calls)

        # Act
        result = toolset.find_people({"description": "spike sorting"})

        # Assert
        self.assertIn("budget exhausted", result["error"])
        self.assertEqual(len(client.calls), requests_before)

    def test_empty_description_is_an_error_without_requests(self):
        # Arrange
        client = FakeOpenAlex(semantic=[_solo(1)])
        toolset = PeopleSearchToolset(oa_client=client)

        # Act
        result = toolset.find_people({"description": "   "})

        # Assert
        self.assertEqual(result, {"error": "description is required"})
        self.assertEqual(client.calls, [])

    def test_no_matching_works_returns_no_people_with_a_note(self):
        # Arrange
        client = FakeOpenAlex()

        # Act
        result = _find(client)

        # Assert
        self.assertEqual(result["people"], [])
        self.assertTrue(result["notes"])
        self.assertEqual(client.calls_to("authors"), [])

    def test_year_and_description_reach_both_searches(self):
        # Arrange
        client = FakeOpenAlex()
        toolset = PeopleSearchToolset(oa_client=client)

        # Act
        toolset.find_people(
            {"description": "spike sorting, high-density probes", "year_from": 2020}
        )

        # Assert
        semantic, keyword = sorted(
            client.calls_to("works"), key=lambda p: "search.semantic" not in p
        )
        self.assertEqual(
            semantic["search.semantic"], "spike sorting, high-density probes"
        )
        self.assertIn("publication_year:>2019", semantic["filter"])
        self.assertIn("publication_year:>2019", keyword["filter"])
        # Commas separate OpenAlex filters, so none reach the keyword value.
        self.assertIn(
            "title_and_abstract.search:spike sorting high-density probes",
            keyword["filter"],
        )

    def test_keywords_drive_the_keyword_search_only(self):
        # Arrange
        client = FakeOpenAlex()
        toolset = PeopleSearchToolset(oa_client=client)
        description = (
            "Hands-on experience sorting spikes from high-density silicon "
            "probes in awake behaving animals"
        )

        # Act
        toolset.find_people(
            {"description": description, "keywords": "spike sorting, Neuropixels"}
        )

        # Assert
        semantic, keyword = sorted(
            client.calls_to("works"), key=lambda p: "search.semantic" not in p
        )
        self.assertEqual(semantic["search.semantic"], description)
        self.assertIn(
            "title_and_abstract.search:spike sorting Neuropixels", keyword["filter"]
        )
        self.assertNotIn("awake", keyword["filter"])

    def test_empty_keyword_search_is_noted_beside_semantic_results(self):
        # Arrange: semantic search finds a paper, keyword search finds none.
        client = FakeOpenAlex(semantic=[_solo(1)])

        # Act
        result = _find(client)

        # Assert
        self.assertEqual(_ids(result), ["A1"])
        self.assertTrue(any("Keyword search" in note for note in result["notes"]))

    def test_no_keyword_note_when_both_searches_match(self):
        # Arrange
        client = FakeOpenAlex(semantic=[_solo(1)], keyword=[_solo(2)])

        # Act
        result = _find(client)

        # Assert
        self.assertNotIn("notes", result)


class FindPeopleRecordTests(TestCase):
    def test_person_carries_openalex_record_fields(self):
        # Arrange
        client = FakeOpenAlex(
            semantic=[
                _work(
                    "W1",
                    "Paper",
                    [
                        _authorship(
                            "A1", "Ash P", "first", institution=("I1", "Old U", "GB")
                        )
                    ],
                    year=2019,
                    doi="https://doi.org/10.1/x",
                )
            ],
            authors={
                "A1": {
                    "id": "https://openalex.org/A1",
                    "display_name": "Ash Placeholder",
                    "orcid": "https://orcid.org/0000-0000-0000-0003",
                    "works_count": 40,
                    "cited_by_count": 900,
                    "summary_stats": {"h_index": 15},
                    "last_known_institutions": [
                        {"display_name": "New U", "country_code": "US"}
                    ],
                }
            },
        )
        # Both searches find the paper, so nothing is noted.
        client.keyword = list(client.semantic)

        # Act
        result = _find(client)

        # Assert
        (person,) = result["people"]
        self.assertEqual(person["name"], "Ash Placeholder")
        self.assertEqual(person["institution"], "New U")
        self.assertEqual(person["country"], "US")
        self.assertEqual(person["orcid"], "0000-0000-0000-0003")
        self.assertEqual(person["h_index"], 15)
        self.assertEqual(person["works_count"], 40)
        self.assertEqual(person["cited_by_count"], 900)
        self.assertEqual(person["openalex_url"], "https://openalex.org/A1")
        self.assertEqual(
            person["matched_works"],
            [
                {
                    "title": "Paper",
                    "year": 2019,
                    "venue": "Journal of Tests",
                    "url": "https://doi.org/10.1/x",
                    "author_position": "first",
                    "author_count": 1,
                }
            ],
        )
        self.assertNotIn("notes", result)

    def test_failed_author_lookup_returns_people_from_their_papers(self):
        # Arrange
        client = FakeOpenAlex(
            semantic=[
                _work(
                    "W1",
                    "Old",
                    [
                        _authorship(
                            "A1", "Ash P", "first", institution=("I1", "U1", "GB")
                        )
                    ],
                    year=2015,
                ),
                _work(
                    "W2",
                    "New",
                    [
                        _authorship(
                            "A1", "Ash P", "last", institution=("I2", "U2", "FR")
                        )
                    ],
                    year=2023,
                ),
            ],
            fail_authors=True,
        )

        # Act
        result = _find(client)

        # Assert: the most recent matched paper's affiliation stands in.
        (person,) = result["people"]
        self.assertEqual(person["name"], "Ash P")
        self.assertEqual(person["institution"], "U2")
        self.assertEqual(person["country"], "FR")
        self.assertIsNone(person["h_index"])
        self.assertTrue(result["notes"])

    def test_failed_lookup_keeps_the_newest_affiliation_over_a_lower_ranked_one(
        self,
    ):
        # Arrange: the best-ranked work is the newer one.
        client = FakeOpenAlex(
            semantic=[
                _work(
                    "W1",
                    "New",
                    [
                        _authorship(
                            "A1", "Ash P", "first", institution=("I2", "U2", "FR")
                        )
                    ],
                    year=2023,
                ),
                _work(
                    "W2",
                    "Old",
                    [
                        _authorship(
                            "A1", "Ash P", "last", institution=("I1", "U1", "GB")
                        )
                    ],
                    year=2015,
                ),
            ],
            fail_authors=True,
        )

        # Act
        result = _find(client)

        # Assert
        (person,) = result["people"]
        self.assertEqual(person["institution"], "U2")
        self.assertEqual(person["country"], "FR")

    def test_one_failed_search_returns_the_other_with_a_note(self):
        # Arrange
        client = FakeOpenAlex(semantic=[_solo(1)], fail_keyword=True)

        # Act
        result = _find(client)

        # Assert
        self.assertEqual(_ids(result), ["A1"])
        self.assertIn("keyword search failed", " ".join(result["notes"]))

    def test_both_searches_failing_is_an_error(self):
        # Arrange
        client = FakeOpenAlex(fail_semantic=True, fail_keyword=True)

        # Act
        result = _find(client)

        # Assert
        self.assertIn("error", result)
        self.assertEqual(client.calls_to("authors"), [])

    def test_tool_runs_through_a_toolset_without_raising(self):
        # Arrange
        client = FakeOpenAlex(semantic=[_solo(1)])
        toolset = PeopleSearchToolset(oa_client=client).as_toolset()

        # Act
        result, stop = toolset.dispatch(FIND_PEOPLE, {"description": "spikes"})

        # Assert
        self.assertFalse(stop)
        self.assertEqual(_ids(result), ["A1"])


class ComposeWithPeopleSearchTests(TestCase):
    def _compose(self, **kwargs):
        empty = Mock(build_tools=Mock(return_value=[]))
        return compose_notebook_toolset(
            note_toolset=empty,
            user_profile_toolset=empty,
            researcher_profile_toolset=empty,
            grant_toolset=empty,
            openalex_toolset=empty,
            citation_toolset=empty,
            web_search_toolset=empty,
            **kwargs,
        )

    def test_people_search_is_offered_when_given(self):
        # Act
        toolset = self._compose(
            people_search_toolset=PeopleSearchToolset(oa_client=FakeOpenAlex())
        )

        # Assert
        self.assertIsInstance(toolset, Toolset)
        self.assertEqual(toolset.names, [FIND_PEOPLE])

    def test_people_search_is_absent_by_default(self):
        # Act
        toolset = self._compose()

        # Assert
        self.assertNotIn(FIND_PEOPLE, toolset.names)


class FindPeopleSinkTests(TestCase):
    def _client(self):
        # One person leads five matching papers.
        return FakeOpenAlex(
            semantic=[
                _work(
                    f"W{i}",
                    f"Paper {i}",
                    [_authorship("A1", "Ash Placeholder", "first")],
                )
                for i in range(1, 6)
            ]
        )

    def test_sink_gets_every_matched_work_while_the_model_gets_three(self):
        # Arrange
        kept = []
        toolset = PeopleSearchToolset(oa_client=self._client(), people_sink=kept.extend)

        # Act
        result = toolset.find_people({"description": "spike sorting"})

        # Assert
        self.assertEqual(len(result["people"][0]["matched_works"]), 3)
        self.assertEqual(result["people"][0]["matched_works_count"], 5)
        (person,) = kept
        self.assertEqual(person["openalex_id"], "A1")
        self.assertEqual(len(person["matched_works"]), 5)

    def test_a_failing_sink_leaves_the_result_and_adds_a_note(self):
        # Arrange
        sink = Mock(side_effect=RuntimeError("database down"))
        toolset = PeopleSearchToolset(oa_client=self._client(), people_sink=sink)

        # Act
        result = toolset.find_people({"description": "spike sorting"})

        # Assert
        self.assertEqual(_ids(result), ["A1"])
        self.assertTrue(any("could not be saved" in note for note in result["notes"]))

    def test_without_a_sink_the_result_is_unchanged(self):
        # Arrange
        with_sink = PeopleSearchToolset(oa_client=self._client(), people_sink=Mock())
        without_sink = PeopleSearchToolset(oa_client=self._client())

        # Act
        a = with_sink.find_people({"description": "spike sorting"})
        b = without_sink.find_people({"description": "spike sorting"})

        # Assert
        self.assertEqual(json.dumps(a), json.dumps(b))
