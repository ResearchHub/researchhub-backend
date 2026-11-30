import csv
import io
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from research_ai.models import RecruitingCandidate, RecruitingList, RecruitingListEntry
from research_ai.services.recruiting_chat.filter_tools import (
    SET_FILTERS,
    RecruitingFilterToolset,
)
from research_ai.services.recruiting_chat.filters import SearchFilters
from research_ai.services.recruiting_chat.list_service import (
    CSV_HEADER,
    RecruitingListService,
)
from research_ai.services.recruiting_chat.service import RecruitingChatService
from research_ai.tests.recruiting_chat.test_recruiting_list_service import person

GERMANY = SearchFilters(countries=("DE",))


def located(index, country="DE", *, kind="education", years=(2016, 2025)):
    """A ``find_people`` person with the author record fields the filters read."""
    return person(
        index,
        country=country,
        openalex_author={
            "last_known_institutions": [
                {
                    "id": f"https://openalex.org/I{index}",
                    "country_code": country,
                    "type": kind,
                    "lineage": [f"https://openalex.org/I{index}"],
                }
            ],
            "counts_by_year": [{"year": y, "works_count": 1} for y in years],
        },
    )


def listed(conversation):
    return list(
        RecruitingListEntry.objects.filter(
            recruiting_list__conversation=conversation
        ).values_list("openalex_id", flat=True)
    )


class RecruitingListFilterTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="recruiter@researchhub_test.com",
            email="recruiter@researchhub_test.com",
        )
        self.conversation = RecruitingChatService().create_conversation(self.user)
        self.lists = RecruitingListService()

    def _list(self, *people):
        self.lists.record_candidates(self.conversation, list(people))
        return self.lists.set_list(
            self.conversation,
            [{"openalex_id": p["openalex_id"], "reason": "Fits."} for p in people],
        )

    def test_candidates_keep_the_values_the_filters_read(self):
        # Act
        self.lists.record_candidates(self.conversation, [located(1, kind="company")])

        # Assert
        record = RecruitingCandidate.objects.get(openalex_id="A1").record
        self.assertEqual(record["sector"], "industry")
        self.assertEqual(record["first_paper_year"], 2016)
        self.assertEqual(record["last_paper_year"], 2025)
        self.assertEqual(record["current_institutions"][0]["country"], "DE")

    def test_people_who_fail_the_filters_are_not_kept_as_candidates(self):
        # Arrange
        self.lists.replace_filters(self.conversation, GERMANY)

        # Act
        self.lists.record_candidates(self.conversation, [located(1), located(2, "US")])

        # Assert
        self.assertEqual(
            list(RecruitingCandidate.objects.values_list("openalex_id", flat=True)),
            ["A1"],
        )

    def test_set_list_refuses_anyone_who_fails_the_filters(self):
        # Arrange: A2 was found before the filter was set.
        self.lists.record_candidates(self.conversation, [located(1), located(2, "US")])
        self.lists.replace_filters(self.conversation, GERMANY)

        # Act
        result = self.lists.set_list(
            self.conversation,
            [
                {"openalex_id": "A1", "reason": "Fits."},
                {"openalex_id": "A2", "reason": "Fits too."},
            ],
            read_version=self.lists.read(self.conversation)["version"],
        )

        # Assert
        self.assertEqual([row["openalex_id"] for row in result["list"]], ["A1"])
        self.assertIn(
            "A2 does not pass the search's filters (location)", result["notes"][0]
        )

    def test_changing_filters_drops_whoever_fails_and_closes_up_ranks(self):
        # Arrange
        self._list(located(1, "US"), located(2), located(3, "US"), located(4))
        version = self.lists.summary(self.conversation)["version"]

        # Act
        change = self.lists.replace_filters(self.conversation, GERMANY)

        # Assert
        self.assertEqual(change["dropped"], ["A1", "A3"])
        self.assertEqual(
            list(
                RecruitingListEntry.objects.order_by("rank").values_list(
                    "openalex_id", "rank"
                )
            ),
            [("A2", 1), ("A4", 2)],
        )
        self.assertEqual(self.lists.summary(self.conversation)["version"], version + 1)
        # Dropped by a filter, not removed by hand.
        self.assertFalse(RecruitingListEntry.all_objects.filter(is_removed=True))

    def test_the_version_moves_even_when_nobody_is_dropped(self):
        # Arrange
        self._list(located(1))
        version = self.lists.summary(self.conversation)["version"]

        # Act
        self.lists.apply_brief_filters(self.conversation, {"sectors": ("academia",)})

        # Assert
        self.assertEqual(self.lists.summary(self.conversation)["version"], version + 1)

    def test_people_dropped_by_a_filter_can_return_when_it_is_lifted(self):
        # Arrange
        self._list(located(1), located(2, "US"))
        self.lists.replace_filters(self.conversation, GERMANY)

        # Act
        self.lists.replace_filters(self.conversation, SearchFilters())
        result = self.lists.set_list(
            self.conversation,
            [{"openalex_id": "A1"}, {"openalex_id": "A2", "reason": "Back."}],
            read_version=self.lists.read(self.conversation)["version"],
        )

        # Assert: A2 is still a candidate, so the agent may list them again.
        self.assertEqual([row["openalex_id"] for row in result["list"]], ["A1", "A2"])

    def test_a_person_the_agent_dropped_can_be_listed_again(self):
        # Arrange
        self._list(located(1), located(2))
        self.lists.set_list(self.conversation, [{"openalex_id": "A1"}])

        # Act
        result = self.lists.set_list(
            self.conversation,
            [{"openalex_id": "A1"}, {"openalex_id": "A2", "reason": "Back."}],
        )

        # Assert: dropping is not removing by hand.
        self.assertEqual([row["openalex_id"] for row in result["list"]], ["A1", "A2"])
        self.assertEqual(self.lists.read(self.conversation)["removed_by_user"], [])

    def test_people_removed_by_hand_stay_removed_when_filters_change(self):
        # Arrange
        self._list(located(1), located(2))
        self.lists.remove_person(self.conversation, "A2")

        # Act
        self.lists.replace_filters(self.conversation, SearchFilters())
        result = self.lists.set_list(
            self.conversation, [{"openalex_id": "A1"}, {"openalex_id": "A2"}]
        )

        # Assert
        self.assertEqual([row["openalex_id"] for row in result["list"]], ["A1"])
        self.assertIn("removed by the user", result["notes"][0])

    def test_rows_without_values_fail_a_set_filter(self):
        # Arrange: a person whose author record was not fetched.
        self._list(person(1))

        # Act
        change = self.lists.replace_filters(
            self.conversation, SearchFilters(experience=("0-5",))
        )

        # Assert
        self.assertEqual(change["dropped"], ["A1"])

    def test_brief_marks_last_until_the_recruiter_changes_that_filter(self):
        # Arrange
        self.lists.apply_brief_filters(
            self.conversation, {"countries": ("DE",), "sectors": ("industry",)}
        )

        # Act: the recruiter changes only the sector.
        change = self.lists.replace_filters(
            self.conversation,
            SearchFilters(countries=("DE",), sectors=("academia",)),
        )

        # Assert
        self.assertEqual(change["filters_from_brief"], ["countries"])
        state = self.lists.filters_state(self.conversation)
        self.assertEqual(state["filters_from_brief"], ["countries"])
        self.assertEqual(state["filters"]["sectors"], ["academia"])

    def test_the_agent_changes_only_the_keys_it_gives(self):
        # Arrange
        self.lists.replace_filters(
            self.conversation, SearchFilters(published_within_years=2)
        )

        # Act
        self.lists.apply_brief_filters(self.conversation, {"countries": ("FR",)})

        # Assert
        state = self.lists.filters_state(self.conversation)
        self.assertEqual(state["filters"]["published_within_years"], 2)
        self.assertEqual(state["filters"]["countries"], ["FR"])
        self.assertEqual(state["filters_from_brief"], ["countries"])

    def test_a_cleared_filter_is_not_marked_from_the_brief(self):
        # Act
        self.lists.apply_brief_filters(self.conversation, {"countries": ()})

        # Assert
        self.assertEqual(
            self.lists.filters_state(self.conversation)["filters_from_brief"], []
        )

    def test_list_api_carries_filters_and_per_person_values(self):
        # Arrange
        self._list(located(1, kind="company"))
        self.lists.apply_brief_filters(self.conversation, {"countries": ("DE",)})

        # Act
        with patch("research_ai.services.recruiting_chat.filters.timezone") as tz:
            tz.now.return_value.year = 2026
            data = RecruitingChatService().get_list(self.conversation)

        # Assert
        self.assertEqual(data["filters"]["countries"], ["DE"])
        self.assertEqual(data["filters_from_brief"], ["countries"])
        self.assertFalse(data["filters_editable"])
        row = data["people"][0]
        self.assertEqual(
            (row["sector"], row["first_paper_year"], row["experience_years"]),
            ("industry", 2016, 10),
        )

    def test_an_empty_list_still_reports_its_filters(self):
        # Act
        data = RecruitingChatService().get_list(self.conversation)

        # Assert
        self.assertEqual(data["filters"], SearchFilters().as_dict())
        self.assertEqual(data["filters_from_brief"], [])

    def test_read_list_shows_the_agent_the_filters(self):
        # Arrange
        self._list(located(1))
        self.lists.replace_filters(self.conversation, GERMANY)

        # Act
        result = self.lists.read(self.conversation)

        # Assert
        self.assertEqual(result["filters_summary"], "Germany")
        self.assertEqual(result["people"][0]["sector"], "academia")

    def test_csv_has_sector_and_experience_columns(self):
        # Arrange
        self._list(located(1, kind="company"))

        # Act
        with patch("research_ai.services.recruiting_chat.filters.timezone") as tz:
            tz.now.return_value.year = 2026
            rows = list(
                csv.reader(io.StringIO(self.lists.export_csv(self.conversation)))
            )

        # Assert
        header, row = rows
        self.assertEqual(header, CSV_HEADER)
        start = header.index("Sector")
        self.assertEqual(
            header[start : start + 3],
            ["Sector", "First paper year", "Years since first paper"],
        )
        self.assertEqual(row[start : start + 3], ["industry", "2016", "10"])


def _place(bare, name, country, kind="education", parents=()):
    """One OpenAlex ``last_known_institutions`` entry."""
    return {
        "id": f"https://openalex.org/{bare}",
        "display_name": name,
        "country_code": country,
        "type": kind,
        "lineage": [f"https://openalex.org/{p}" for p in (bare, *parents)],
    }


def two_places(index, first, second):
    """A person whose first listed institution is ``first``; the table shows it
    (``institution``/``country``) unless a filter says otherwise."""
    return person(
        index,
        institution=first["display_name"],
        country=first["country_code"],
        openalex_author={
            "last_known_institutions": [first, second],
            "counts_by_year": [{"year": timezone.now().year, "works_count": 1}],
        },
    )


class ShownPositionTests(TestCase):
    """The institution, country and sector shown agree with the filters."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="recruiter@researchhub_test.com",
            email="recruiter@researchhub_test.com",
        )
        self.conversation = RecruitingChatService().create_conversation(self.user)
        self.lists = RecruitingListService()

    def _list(self, *people):
        self.lists.record_candidates(self.conversation, list(people))
        self.lists.set_list(
            self.conversation,
            [{"openalex_id": p["openalex_id"], "reason": "Fits."} for p in people],
        )

    def _shown(self):
        """(institution, country, sector) of the first row in each output."""
        api = RecruitingChatService().get_list(self.conversation)["people"][0]
        agent = self.lists.read(self.conversation)["people"][0]
        rows = list(csv.reader(io.StringIO(self.lists.export_csv(self.conversation))))
        header, row = rows[0], rows[1]
        return {
            "api": (api["institution"], api["country"], api["sector"]),
            "agent": (agent["institution"], agent["country"], agent["sector"]),
            "csv": (
                row[header.index("Institution")],
                row[header.index("Country")],
                row[header.index("Sector")],
            ),
        }

    def test_only_at_shows_the_matching_institution_listed_second(self):
        # Arrange: works first for a company, second at a lab of I9.
        self._list(
            two_places(
                1,
                _place("I1", "Example Corp", "US", kind="company"),
                _place("I2", "Example Lab", "DE", kind="facility", parents=("I9",)),
            )
        )

        # Act
        self.lists.replace_filters(
            self.conversation,
            SearchFilters(institutions_include=(("I9", "Example University"),)),
        )

        # Assert
        for output, shown in self._shown().items():
            with self.subTest(output=output):
                self.assertEqual(shown, ("Example Lab", "DE", "academia"))

    def test_a_country_filter_shows_the_institution_in_that_country(self):
        # Arrange
        self._list(
            two_places(
                1,
                _place("I1", "Example Institute", "US"),
                _place("I2", "Example University", "FR"),
            )
        )

        # Act
        self.lists.replace_filters(self.conversation, SearchFilters(countries=("FR",)))

        # Assert
        for output, shown in self._shown().items():
            with self.subTest(output=output):
                self.assertEqual(shown, ("Example University", "FR", "academia"))

    def test_all_institution_filters_must_hold_for_the_same_institution(self):
        # Arrange: one place is in France, the other is the company.
        self._list(
            two_places(
                1,
                _place("I1", "Example University", "FR"),
                _place("I2", "Example Corp", "FR", kind="company"),
            )
        )

        # Act
        self.lists.replace_filters(
            self.conversation, SearchFilters(countries=("FR",), sectors=("industry",))
        )

        # Assert
        self.assertEqual(self._shown()["api"], ("Example Corp", "FR", "industry"))

    def test_a_row_stored_without_names_falls_back_to_its_institution(self):
        # Arrange: a row written before institution names were kept.
        self._list(
            two_places(
                1,
                _place("I1", "Example Corp", "US", kind="company"),
                _place("I2", "Example University", "FR"),
            )
        )
        entry = RecruitingListEntry.objects.get(openalex_id="A1")
        for place in entry.current_institutions:
            place.pop("name")
        entry.save(update_fields=["current_institutions"])

        # Act
        self.lists.replace_filters(self.conversation, SearchFilters(countries=("FR",)))

        # Assert: the stored first institution, as before this change.
        self.assertEqual(self._shown()["api"], ("Example Corp", "US", "academia"))

    def test_without_institution_filters_the_first_institution_stands(self):
        # Arrange
        self._list(
            two_places(
                1,
                _place("I1", "Example Corp", "US", kind="company"),
                _place("I2", "Example University", "FR"),
            )
        )

        # Act
        self.lists.replace_filters(
            self.conversation, SearchFilters(published_within_years=5)
        )

        # Assert
        for output, shown in self._shown().items():
            with self.subTest(output=output):
                self.assertEqual(shown, ("Example Corp", "US", "industry"))

    def test_new_rows_keep_institution_names(self):
        # Act
        self._list(
            two_places(
                1,
                _place("I1", "Example Corp", "US", kind="company"),
                _place("I2", "Example University", "FR"),
            )
        )

        # Assert
        entry = RecruitingListEntry.objects.get(openalex_id="A1")
        self.assertEqual(
            [place["name"] for place in entry.current_institutions],
            ["Example Corp", "Example University"],
        )


class SetFiltersToolTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="recruiter@researchhub_test.com",
            email="recruiter@researchhub_test.com",
        )
        self.conversation = RecruitingChatService().create_conversation(self.user)
        self.lists = RecruitingListService()
        self.tool = next(
            tool
            for tool in RecruitingFilterToolset(
                conversation=self.conversation
            ).build_tools()
            if tool.name == SET_FILTERS
        )

    def test_regions_become_countries_and_the_list_is_pruned_at_once(self):
        # Arrange
        self.lists.record_candidates(self.conversation, [located(1), located(2, "US")])
        self.lists.set_list(
            self.conversation,
            [
                {"openalex_id": "A1", "reason": "x"},
                {"openalex_id": "A2", "reason": "y"},
            ],
        )

        # Act
        result = self.tool.handler({"countries": ["DACH"], "sectors": ["academia"]})

        # Assert
        self.assertEqual(
            result["summary"], "Austria, Switzerland, Germany; academia only"
        )
        self.assertEqual(result["dropped"], ["A2"])
        self.assertEqual(result["count"], 1)
        self.assertEqual(listed(self.conversation), ["A1"])
        recruiting_list = RecruitingList.objects.get(conversation=self.conversation)
        self.assertEqual(recruiting_list.filters["countries"], ["AT", "CH", "DE"])
        self.assertEqual(recruiting_list.filters_from_brief, ["countries", "sectors"])
        self.assertEqual(result["version"], recruiting_list.version)

    def test_invalid_filters_come_back_as_an_error_and_save_nothing(self):
        # Act
        result = self.tool.handler({"countries": ["Atlantis"], "experience": ["x"]})

        # Assert
        self.assertEqual(set(result["errors"]), {"countries", "experience"})
        self.assertTrue(self.lists.filters(self.conversation).is_empty)

    def test_nothing_given_is_an_error(self):
        # Act / Assert
        self.assertIn("error", self.tool.handler({}))
