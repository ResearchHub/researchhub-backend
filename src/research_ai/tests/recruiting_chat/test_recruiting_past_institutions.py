from unittest import TestCase

from django.test import TestCase as DjangoTestCase

from research_ai.models import RecruitingCandidate, RecruitingListEntry
from research_ai.services.recruiting_chat.list_service import RecruitingListService
from research_ai.services.recruiting_chat.past_institutions import (
    MAX_PAST_INSTITUTIONS,
    past_institutions,
)
from research_ai.services.recruiting_chat.service import RecruitingChatService
from research_ai.tests.recruiting_chat.refill_helpers import make_user
from research_ai.tests.recruiting_chat.test_recruiting_list_service import person


def _place(index, parents=()):
    return {
        "id": f"https://openalex.org/I{index}",
        "display_name": f"Institute {index}",
        "lineage": [f"https://openalex.org/I{i}" for i in (index, *parents)],
    }


def _affiliation(index, years, parents=()):
    return {
        "institution": _place(index, parents),
        "years": sorted(years, reverse=True),
    }


def _author(*affiliations, current=()):
    return {
        "last_known_institutions": list(current),
        "affiliations": list(affiliations),
    }


def _rows(author):
    """``(id, first_year, last_year)`` of each past institution."""
    return [
        (row["id"], row["first_year"], row["last_year"])
        for row in past_institutions(author)
    ]


class PastInstitutionsTests(TestCase):
    def test_latest_first_with_the_years_of_papers(self):
        # Act
        result = past_institutions(
            _author(
                _affiliation(1, range(2005, 2010)), _affiliation(2, [2011, 2013, 2015])
            )
        )

        # Assert
        self.assertEqual(
            result,
            [
                {
                    "id": "I2",
                    "name": "Institute 2",
                    "first_year": 2011,
                    "last_year": 2015,
                },
                {
                    "id": "I1",
                    "name": "Institute 1",
                    "first_year": 2005,
                    "last_year": 2009,
                },
            ],
        )

    def test_an_institution_with_papers_in_fewer_than_three_years_is_left_out(self):
        # Act
        rows = _rows(
            _author(
                _affiliation(1, [2010]),
                _affiliation(2, [2010, 2011]),
                _affiliation(3, [2010, 2011, 2012]),
            )
        )

        # Assert
        self.assertEqual(rows, [("I3", 2010, 2012)])

    def test_years_far_from_the_rest_do_not_stretch_the_span(self):
        # Act
        rows = _rows(
            _author(
                _affiliation(1, [1985, 2004, 2005, 2006, 2007, 2021]),
                _affiliation(2, [1990, 2000, 2010]),
            )
        )

        # Assert
        self.assertEqual(rows, [("I1", 2004, 2007)])

    def test_a_gap_of_three_years_ends_a_run_and_one_of_two_does_not(self):
        # Act
        rows = _rows(_author(_affiliation(1, [2000, 2002, 2004, 2007, 2008])))

        # Assert
        self.assertEqual(rows, [("I1", 2000, 2004)])

    def test_the_later_of_two_equally_long_runs_counts(self):
        # Act
        rows = _rows(_author(_affiliation(1, [2000, 2001, 2002, 2012, 2013, 2014])))

        # Assert
        self.assertEqual(rows, [("I1", 2012, 2014)])

    def test_current_institutions_and_what_contains_them_are_not_past(self):
        # Arrange: I1 is part of I10; I2 is another part of it.
        author = _author(
            _affiliation(1, range(2015, 2024), parents=(10,)),
            _affiliation(10, range(2000, 2024)),
            _affiliation(2, range(2005, 2010), parents=(10,)),
            current=[_place(1, parents=(10,))],
        )

        # Act
        rows = _rows(author)

        # Assert
        self.assertEqual(rows, [("I2", 2005, 2009)])

    def test_an_organisation_its_parts_cover_is_left_out(self):
        # Act
        rows = _rows(
            _author(
                _affiliation(10, range(2000, 2010)),
                _affiliation(1, range(2000, 2006), parents=(10,)),
                _affiliation(2, range(2005, 2010), parents=(10,)),
            )
        )

        # Assert
        self.assertEqual(rows, [("I2", 2005, 2009), ("I1", 2000, 2005)])

    def test_an_organisation_with_years_of_its_own_stays(self):
        # Act
        rows = _rows(
            _author(
                _affiliation(10, range(2000, 2010)),
                _affiliation(1, range(2000, 2004), parents=(10,)),
            )
        )

        # Assert
        self.assertEqual(rows, [("I10", 2000, 2009), ("I1", 2000, 2003)])

    def test_the_longest_are_kept_when_there_are_too_many(self):
        # Arrange: one more than fits, the oldest with the fewest years.
        places = MAX_PAST_INSTITUTIONS + 1
        author = _author(
            *(
                _affiliation(index, range(1990 + index, 1993 + index + index))
                for index in range(1, places + 1)
            )
        )

        # Act
        rows = _rows(author)

        # Assert
        self.assertEqual(len(rows), MAX_PAST_INSTITUTIONS)
        self.assertNotIn("I1", [bare for bare, _first, _last in rows])

    def test_odd_records_are_skipped(self):
        # Arrange
        years = range(2000, 2005)
        author = {
            "last_known_institutions": [None, "odd"],
            "affiliations": [
                None,
                "odd",
                {"years": [2001, 2002, 2003]},
                {"institution": None, "years": [2001, 2002, 2003]},
                {"institution": {"id": None, "display_name": "Nowhere"}},
                {
                    "institution": {
                        "id": "https://openalex.org/I7",
                        "display_name": None,
                    },
                    "years": list(years),
                },
                {
                    "institution": {
                        "id": "https://openalex.org/I8",
                        "display_name": " ",
                    },
                    "years": list(years),
                },
                {"institution": _place(1), "years": None},
                {"institution": _place(2), "years": ["2001", True, 2002, 2003, 2004]},
            ],
        }

        # Act & Assert
        self.assertEqual(_rows(author), [("I2", 2002, 2004)])

    def test_nothing_without_affiliations(self):
        # Act & Assert
        for author in (None, "odd", {}, {"affiliations": None}):
            self.assertEqual(past_institutions(author), [])


class ListPastInstitutionsTests(DjangoTestCase):
    def setUp(self):
        self.user = make_user("recruiter")
        self.conversation = RecruitingChatService().create_conversation(self.user)
        self.lists = RecruitingListService()

    def _record(self, index, *affiliations):
        author = _author(*affiliations)
        self.lists.record_candidates(
            self.conversation, [person(index, openalex_author=author)]
        )

    def _list(self, index):
        return self.lists.set_list(
            self.conversation, [{"openalex_id": f"A{index}", "reason": "Fits."}]
        )

    def _person(self):
        return self.lists.representation(self.conversation)["people"][0]

    def test_the_list_api_sends_the_past_institutions_of_the_record(self):
        # Arrange
        self._record(1, _affiliation(9, range(2005, 2010)))

        # Act
        self._list(1)

        # Assert
        expected = [
            {
                "id": "I9",
                "name": "Institute 9",
                "first_year": 2005,
                "last_year": 2009,
            }
        ]
        self.assertEqual(self._person()["past_institutions"], expected)
        entry = RecruitingListEntry.objects.get(openalex_id="A1")
        self.assertEqual(entry.past_institutions, expected)
        self.assertEqual(
            self.lists.person(self.conversation, "A1")["past_institutions"], expected
        )

    def test_a_row_without_past_institutions_sends_an_empty_list(self):
        # Arrange: a candidate recorded before the field existed.
        self._record(1)
        candidate = RecruitingCandidate.objects.get(openalex_id="A1")
        del candidate.record["past_institutions"]
        candidate.save()

        # Act
        self._list(1)

        # Assert
        self.assertEqual(self._person()["past_institutions"], [])

    def test_the_agent_is_not_given_them(self):
        # Arrange
        self._record(1, _affiliation(9, range(2005, 2010)))

        # Act
        result = self._list(1)
        read = self.lists.read(self.conversation)

        # Assert
        self.assertNotIn("past_institutions", str(result))
        self.assertNotIn("past_institutions", str(read))
        self.assertNotIn("Institute 9", str(read))
