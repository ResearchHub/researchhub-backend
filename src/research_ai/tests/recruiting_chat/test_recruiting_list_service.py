import csv
import io
import json
from unittest.mock import Mock

from django.contrib.auth import get_user_model
from django.test import TestCase

from research_ai.models import RecruitingListEntry
from research_ai.services.agent.tools import MAX_TOOL_RESULT_BYTES
from research_ai.services.recruiting_chat.list_service import (
    CSV_HEADER,
    MAX_LIST_PEOPLE,
    RecruitingListService,
)
from research_ai.services.recruiting_chat.list_tools import RecruitingListToolset
from research_ai.services.recruiting_chat.service import RecruitingChatService


def person(index, *, works=5, **fields):
    """One person as find_people hands them to its sink."""
    return {
        "rank": index,
        "openalex_id": f"A{index}",
        "openalex_url": f"https://openalex.org/A{index}",
        "name": f"Person{index} Placeholder",
        "institution": f"Institute {index}",
        "country": "DE",
        "orcid": f"0000-0000-0000-{index:04d}",
        "h_index": 10 + index,
        "works_count": 100 + index,
        "cited_by_count": 1000 + index,
        "score": 1.0,
        "matched_works_count": works,
        "matched_works": [
            {
                "title": f"Paper {index}.{w}",
                "year": 2020 + w,
                "venue": "Journal of Tests",
                "url": f"https://doi.org/10.1/{index}.{w}",
                "author_position": "first",
                "author_count": 3,
            }
            for w in range(1, works + 1)
        ],
        **fields,
    }


def ids(result):
    return [row["openalex_id"] for row in result["list"]]


class RecruitingListServiceTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="recruiter@researchhub_test.com",
            email="recruiter@researchhub_test.com",
        )
        self.conversation = RecruitingChatService().create_conversation(self.user)
        self.lists = RecruitingListService()

    def _found(self, *indexes, conversation=None):
        self.lists.record_candidates(
            conversation or self.conversation, [person(i) for i in indexes]
        )

    def test_publishes_people_find_people_returned_with_server_filled_fields(self):
        # Arrange
        self._found(1, 2)

        # Act: the model tries to supply its own name and metrics.
        result = self.lists.set_list(
            self.conversation,
            [
                {
                    "openalex_id": "https://openalex.org/a2",
                    "reason": "Leads  the\nfield.",
                    "name": "Invented Name",
                    "h_index": 999,
                    "institution": "Nowhere",
                },
                {"openalex_id": "A1", "reason": "Strong methods."},
            ],
        )

        # Assert
        self.assertEqual(ids(result), ["A2", "A1"])
        self.assertTrue(result["changed"])
        self.assertEqual(result["version"], 1)
        self.assertNotIn("notes", result)
        entry = RecruitingListEntry.objects.get(openalex_id="A2")
        self.assertEqual(entry.rank, 1)
        self.assertEqual(entry.name, "Person2 Placeholder")
        self.assertEqual(entry.institution, "Institute 2")
        self.assertEqual(entry.h_index, 12)
        self.assertEqual(entry.reason, "Leads the field.")
        self.assertEqual(len(entry.works), 5)

    def test_refuses_people_find_people_did_not_return_in_this_chat(self):
        # Arrange: A3 was found, but in another chat.
        self._found(1)
        other_chat = RecruitingChatService().create_conversation(self.user)
        self._found(3, conversation=other_chat)

        # Act
        result = self.lists.set_list(
            self.conversation,
            [
                {"openalex_id": "A1", "reason": "Found here."},
                {"openalex_id": "A3", "reason": "Found elsewhere."},
                {"openalex_id": "A9", "reason": "Never found."},
                {"openalex_id": "not an id", "reason": "Bad id."},
            ],
        )

        # Assert
        self.assertEqual(ids(result), ["A1"])
        notes = " ".join(result["notes"])
        self.assertIn("A3 was not returned by find_people", notes)
        self.assertIn("A9 was not returned by find_people", notes)
        self.assertIn("not an OpenAlex author id", notes)

    def test_revises_without_resending_unchanged_reasons(self):
        # Arrange
        self._found(1, 2, 3)
        self.lists.set_list(
            self.conversation,
            [
                {"openalex_id": "A1", "reason": "First reason."},
                {"openalex_id": "A2", "reason": "Second reason."},
            ],
        )

        # Act: reorder, drop A2, add A3, reword nothing.
        result = self.lists.set_list(
            self.conversation,
            [{"openalex_id": "A3", "reason": "Newcomer."}, {"openalex_id": "A1"}],
        )

        # Assert
        self.assertEqual(ids(result), ["A3", "A1"])
        self.assertEqual(result["added"], ["A3"])
        self.assertEqual(result["dropped"], ["A2"])
        self.assertEqual(result["version"], 2)
        reasons = dict(RecruitingListEntry.objects.values_list("openalex_id", "reason"))
        self.assertEqual(reasons, {"A3": "Newcomer.", "A1": "First reason."})

    def test_a_newcomer_needs_a_reason(self):
        # Arrange
        self._found(1, 2)

        # Act
        result = self.lists.set_list(
            self.conversation,
            [{"openalex_id": "A1", "reason": "Fits."}, {"openalex_id": "A2"}],
        )

        # Assert
        self.assertEqual(ids(result), ["A1"])
        self.assertIn("A2 needs a reason", result["notes"][0])

    def test_an_unchanged_list_keeps_its_version(self):
        # Arrange
        self._found(1)
        self.lists.set_list(self.conversation, [{"openalex_id": "A1", "reason": "R."}])

        # Act
        result = self.lists.set_list(self.conversation, [{"openalex_id": "A1"}])

        # Assert
        self.assertFalse(result["changed"])
        self.assertEqual(result["version"], 1)

    def test_a_request_with_nothing_listable_leaves_the_list_alone(self):
        # Arrange
        self._found(1)
        self.lists.set_list(self.conversation, [{"openalex_id": "A1", "reason": "R."}])

        # Act
        result = self.lists.set_list(
            self.conversation, [{"openalex_id": "A9", "reason": "Unknown."}]
        )

        # Assert
        self.assertFalse(result["changed"])
        self.assertEqual(ids(result), ["A1"])
        self.assertIn("unchanged", result["notes"][-1])

    def test_a_request_of_only_malformed_ids_leaves_the_list_alone(self):
        # Arrange
        self._found(1)
        self.lists.set_list(self.conversation, [{"openalex_id": "A1", "reason": "R."}])

        # Act
        result = self.lists.set_list(
            self.conversation, [{"openalex_id": "not an id", "reason": "Fits."}]
        )

        # Assert
        self.assertFalse(result["changed"])
        self.assertEqual(ids(result), ["A1"])
        self.assertIn("unchanged", result["notes"][-1])

    def test_a_person_the_agent_dropped_can_be_added_back(self):
        # Arrange
        self._found(1, 2)
        self.lists.set_list(
            self.conversation,
            [
                {"openalex_id": "A1", "reason": "R."},
                {"openalex_id": "A2", "reason": "R."},
            ],
        )
        self.lists.set_list(self.conversation, [{"openalex_id": "A1"}])

        # Act
        result = self.lists.set_list(
            self.conversation,
            [{"openalex_id": "A1"}, {"openalex_id": "A2", "reason": "Back."}],
        )

        # Assert: dropped, not removed by the user, so it comes back.
        self.assertEqual(ids(result), ["A1", "A2"])
        self.assertEqual(result["added"], ["A2"])
        self.assertNotIn("notes", result)
        self.assertEqual(self.lists.read(self.conversation)["removed_by_user"], [])

    def test_an_empty_list_clears_it(self):
        # Arrange
        self._found(1)
        self.lists.set_list(self.conversation, [{"openalex_id": "A1", "reason": "R."}])

        # Act
        result = self.lists.set_list(self.conversation, [])

        # Assert
        self.assertEqual(result["count"], 0)
        self.assertEqual(result["dropped"], ["A1"])

    def test_the_list_holds_at_most_one_hundred_people(self):
        # Arrange
        indexes = range(1, MAX_LIST_PEOPLE + 6)
        self._found(*indexes)

        # Act
        result = self.lists.set_list(
            self.conversation,
            [{"openalex_id": f"A{i}", "reason": "Fits."} for i in indexes],
        )

        # Assert
        self.assertEqual(result["count"], MAX_LIST_PEOPLE)
        self.assertEqual(ids(result)[-1], f"A{MAX_LIST_PEOPLE}")
        self.assertIn("at most 100 people; the last 5", result["notes"][0])
        self.assertLess(len(json.dumps(result).encode()), MAX_TOOL_RESULT_BYTES)

    def test_a_person_removed_by_hand_stays_removed(self):
        # Arrange
        self._found(1, 2, 3)
        self.lists.set_list(
            self.conversation,
            [{"openalex_id": f"A{i}", "reason": "Fits."} for i in (1, 2, 3)],
        )

        # Act
        summary = self.lists.remove_person(self.conversation, "A2")
        result = self.lists.set_list(
            self.conversation,
            [
                {"openalex_id": "A1"},
                {"openalex_id": "A2", "reason": "Back again."},
                {"openalex_id": "A3"},
            ],
        )

        # Assert: removed, ranks closed up, and refused with a note.
        self.assertEqual(summary["count"], 2)
        self.assertEqual(summary["version"], 2)
        self.assertEqual(ids(result), ["A1", "A3"])
        self.assertIn("A2 was removed by the user", result["notes"][0])
        self.assertNotIn("error", result)
        read = self.lists.read(self.conversation)
        self.assertEqual([p["rank"] for p in read["people"]], [1, 2])
        self.assertEqual(
            read["removed_by_user"],
            [{"openalex_id": "A2", "name": "Person2 Placeholder"}],
        )

    def test_removing_someone_not_on_the_list_finds_nothing(self):
        # Act / Assert
        self.assertIsNone(self.lists.remove_person(self.conversation, "A1"))

    def test_read_bounds_its_size_with_a_full_list_of_long_text(self):
        # Arrange: 100 people, long non-ASCII titles and reasons.
        indexes = range(1, MAX_LIST_PEOPLE + 1)
        self.lists.record_candidates(
            self.conversation,
            [
                person(i, name="Zoë Ñúñez Placeholder")
                | {
                    "matched_works": [
                        {"title": "研究" * 150, "url": "https://doi.org/x"}
                    ]
                    * 3
                }
                for i in indexes
            ],
        )
        self.lists.set_list(
            self.conversation,
            [{"openalex_id": f"A{i}", "reason": "é" * 400} for i in indexes],
        )

        # Act
        result = (
            RecruitingListToolset(conversation=self.conversation)
            .build_tools()[1]
            .handler({})
        )

        # Assert
        self.assertEqual(result["count"], MAX_LIST_PEOPLE)
        self.assertLess(len(json.dumps(result).encode()), MAX_TOOL_RESULT_BYTES)

    def test_csv_lists_the_people_on_the_list_best_first(self):
        # Arrange
        self._found(1, 2, 3)
        self.lists.set_list(
            self.conversation,
            [
                {"openalex_id": "A2", "reason": "=HYPERLINK(evil)"},
                {"openalex_id": "A1", "reason": "Fits."},
                {"openalex_id": "A3", "reason": "Fits too."},
            ],
        )
        self.lists.remove_person(self.conversation, "A3")

        # Act
        rows = list(csv.reader(io.StringIO(self.lists.export_csv(self.conversation))))

        # Assert
        header, first, second = rows
        self.assertEqual(header, CSV_HEADER)
        self.assertEqual(
            first[:14],
            [
                "1",
                "Person2 Placeholder",
                "Institute 2",
                "DE",
                "'=HYPERLINK(evil)",
                "0000-0000-0000-0002",
                "",
                "",
                "",
                "",
                "https://openalex.org/A2",
                "12",
                "102",
                "1002",
            ],
        )
        # Sector and experience are unknown without an author record.
        self.assertEqual(first[14:17], ["", "", ""])
        self.assertEqual(
            first[17:],
            [
                "Paper 2.1",
                "https://doi.org/10.1/2.1",
                "Paper 2.2",
                "https://doi.org/10.1/2.2",
                "Paper 2.3",
                "https://doi.org/10.1/2.3",
            ],
        )
        self.assertEqual(second[1], "Person1 Placeholder")

    def test_representation_shows_three_papers_and_the_removed(self):
        # Arrange
        self._found(1, 2)
        self.lists.set_list(
            self.conversation,
            [{"openalex_id": f"A{i}", "reason": "Fits."} for i in (1, 2)],
        )
        self.lists.remove_person(self.conversation, "A1")

        # Act
        data = self.lists.representation(self.conversation)

        # Assert
        self.assertEqual(data["version"], 2)
        (row,) = data["people"]
        self.assertEqual(row["rank"], 1)
        self.assertEqual(row["openalex_url"], "https://openalex.org/A2")
        self.assertEqual(row["orcid_url"], "https://orcid.org/0000-0000-0000-0002")
        self.assertEqual(len(row["key_papers"]), 3)
        self.assertEqual(row["matched_papers_count"], 5)
        self.assertEqual(data["removed"][0]["openalex_id"], "A1")

    def test_a_later_search_replaces_a_candidates_record(self):
        # Arrange
        self._found(1)

        # Act
        self.lists.record_candidates(
            self.conversation, [person(1, institution="New Institute")]
        )
        self.lists.set_list(self.conversation, [{"openalex_id": "A1", "reason": "R."}])

        # Assert
        self.assertEqual(
            RecruitingListEntry.objects.get(openalex_id="A1").institution,
            "New Institute",
        )

    def test_the_tool_reports_a_failure_instead_of_raising(self):
        # Arrange
        broken = Mock()
        broken.set_list.side_effect = RuntimeError("database down")
        broken.read.side_effect = RuntimeError("database down")
        toolset = RecruitingListToolset(
            conversation=self.conversation, list_service=broken
        )
        set_list, read_list = toolset.build_tools()

        # Act / Assert
        self.assertIn("error", set_list.handler({"brief": "Any.", "people": []}))
        self.assertIn("error", read_list.handler({}))
