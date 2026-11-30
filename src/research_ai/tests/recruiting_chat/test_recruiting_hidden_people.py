"""People a filter change hides, and how they come back."""

import csv
import importlib
import io
import json
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from rest_framework.test import APITestCase

from research_ai.models import RecruitingList, RecruitingListEntry
from research_ai.services.agent.tools import MAX_TOOL_RESULT_BYTES
from research_ai.services.recruiting_chat.access_service import (
    RecruitingAccessService,
)
from research_ai.services.recruiting_chat.contact_lookup import FOUND, ContactResult
from research_ai.services.recruiting_chat.contact_service import (
    RecruitingContactService,
)
from research_ai.services.recruiting_chat.filter_tools import (
    SET_FILTERS,
    RecruitingFilterToolset,
)
from research_ai.services.recruiting_chat.filters import SearchFilters
from research_ai.services.recruiting_chat.limits import FREE_VISIBLE_PEOPLE
from research_ai.services.recruiting_chat.list_service import (
    MAX_LIST_PEOPLE,
    RecruitingListService,
)
from research_ai.services.recruiting_chat.list_tools import (
    READ_LIST,
    SET_LIST,
    RecruitingListToolset,
)
from research_ai.services.recruiting_chat.service import RecruitingChatService
from research_ai.services.usage_budget import UsageLimitExceededError
from research_ai.tests.agent.persistence_test_helpers import (
    FakeProvider,
    text_turn,
    tool_turn,
)
from research_ai.tests.notebook_chat.test_people_search_tools import FakeOpenAlex
from research_ai.tests.recruiting_chat.helpers import onboard_recruiter
from research_ai.tests.recruiting_chat.test_recruiting_chat_views import (
    CHATS_URL,
    MODEL_SETTINGS,
)
from research_ai.tests.recruiting_chat.test_recruiting_list_filters import (
    GERMANY,
    listed,
    located,
)
from research_ai.tests.recruiting_chat.test_recruiting_list_service import person

ADMISSION = "research_ai.services.notebook_chat.service.atomic_turn_admission"
DELAY = "research_ai.tasks.run_notebook_chat_turn_task.delay"
NO_FILTERS = SearchFilters()
GERMANY_OR_US = SearchFilters(countries=("DE", "US"))
EMAIL = "person@uni.example.edu"
SOURCE = "https://uni.example.edu/person"


def _user(name, **fields):
    return get_user_model().objects.create_user(
        username=f"{name}@researchhub_test.com",
        email=f"{name}@researchhub_test.com",
        **fields,
    )


def _tools(toolset):
    return {tool.name: tool.handler for tool in toolset.build_tools()}


class HiddenPeopleTestCase(TestCase):
    """A1 and A3 are in the United States, A2 and A4 in Germany."""

    def setUp(self):
        self.user = _user("recruiter", is_staff=True)
        self.conversation = self.service.create_conversation(self.user, title="Chem")
        self.lists = RecruitingListService()
        self.type("Hiring a protein chemist")
        self.put(located(1, "US"), located(2), located(3, "US"), located(4))

    @property
    def service(self):
        # Not kept: a service cannot be pickled, so a failing subtest of a
        # parallel run could not report itself.
        return RecruitingChatService()

    def type(self, text):
        """The recruiter types a message; no turn runs."""
        return self.service.engine.conversations.add_human_message(
            self.conversation, text
        )

    def apply(self, filters):
        """The recruiter's Apply, as the API runs it, with no budget for a turn."""
        with patch(ADMISSION, side_effect=UsageLimitExceededError(Mock())):
            return self.service.update_filters(self.conversation, filters.as_dict())

    def put(self, *people):
        """Find ``people`` and list exactly them, with a reason each."""
        self.lists.record_candidates(self.conversation, list(people))
        return self.set_list(
            *(
                {"openalex_id": p["openalex_id"], "reason": f"Why {p['openalex_id']}."}
                for p in people
            )
        )

    def set_list(self, *people):
        return self.lists.set_list(
            self.conversation,
            [p if isinstance(p, dict) else {"openalex_id": p} for p in people],
            read_version=self.lists.read(self.conversation)["version"],
        )

    def agent_filters(self, *countries):
        toolset = RecruitingFilterToolset(conversation=self.conversation)
        return _tools(toolset)[SET_FILTERS]({"countries": list(countries)})

    def entry(self, openalex_id):
        return RecruitingListEntry.objects.get(openalex_id=openalex_id)

    def listed(self):
        return listed(self.conversation)

    def unread(self):
        return RecruitingList.objects.get(
            conversation=self.conversation
        ).unread_change_version

    def passing_again(self):
        read = self.lists.read(self.conversation)["passing_again"]
        return [row["openalex_id"] for row in read]


class HideTests(HiddenPeopleTestCase):
    def test_apply_hides_whoever_fails_and_keeps_what_the_list_knew(self):
        # Arrange
        RecruitingListEntry.objects.filter(openalex_id="A1").update(
            email=EMAIL, email_source_url=SOURCE, email_status=FOUND
        )

        # Act
        change = self.lists.replace_filters(self.conversation, GERMANY)

        # Assert
        self.assertEqual(change["hidden"], ["A1", "A3"])
        self.assertEqual(self.listed(), ["A2", "A4"])
        entry = self.entry("A1")
        self.assertTrue(entry.is_hidden)
        self.assertFalse(entry.is_removed)
        self.assertEqual(
            (entry.rank, entry.reason, entry.email, entry.email_status),
            (1, "Why A1.", EMAIL, FOUND),
        )

    def test_people_the_agent_drops_are_deleted_and_never_come_back(self):
        # Arrange
        self.set_list("A1", "A2")

        # Act
        self.apply(GERMANY)
        self.apply(NO_FILTERS)

        # Assert
        self.assertEqual(self.listed(), ["A1", "A2"])
        self.assertEqual(RecruitingListEntry.all_objects.count(), 2)

    def test_people_removed_by_hand_never_come_back(self):
        # Arrange: A3 is removed, then the filter that they fail comes and goes.
        self.lists.remove_person(self.conversation, "A3")

        # Act
        self.apply(GERMANY)
        self.apply(NO_FILTERS)
        self.set_list("A1", "A2", "A3", "A4")

        # Assert
        self.assertEqual(self.listed(), ["A1", "A2", "A4"])
        removed = RecruitingListEntry.all_objects.get(openalex_id="A3")
        self.assertTrue(removed.is_removed)
        self.assertFalse(removed.is_hidden)

    def test_an_email_lookup_in_flight_stores_its_result(self):
        # Arrange: the worker task runs after the person was hidden.
        contacts = RecruitingContactService(
            events=Mock(),
            enqueue=Mock(),
            lookup=Mock(
                find=Mock(
                    return_value=ContactResult(FOUND, email=EMAIL, source_url=SOURCE)
                )
            ),
        )
        contacts.request_lookup(self.conversation, "A1")
        self.apply(GERMANY)
        version = self.lists.summary(self.conversation)["version"]

        # Act
        status = contacts.run_lookup(self.entry("A1").id)

        # Assert: nothing of it shows on the list until they are back.
        self.assertEqual(status, FOUND)
        self.assertEqual(self.entry("A1").email, EMAIL)
        self.assertEqual(self.lists.summary(self.conversation)["version"], version)
        self.apply(NO_FILTERS)
        people = self.lists.representation(self.conversation)["people"]
        self.assertEqual(people[0]["email"], EMAIL)


class RestoreTests(HiddenPeopleTestCase):
    def test_apply_puts_people_back_in_their_places(self):
        # Arrange
        self.apply(GERMANY)
        version = self.lists.summary(self.conversation)["version"]

        # Act
        self.apply(NO_FILTERS)

        # Assert
        people = self.lists.representation(self.conversation)["people"]
        self.assertEqual(
            [(p["rank"], p["openalex_id"], p["reason"]) for p in people],
            [(i, f"A{i}", f"Why A{i}.") for i in range(1, 5)],
        )
        self.assertGreater(self.lists.summary(self.conversation)["version"], version)

    def test_the_result_names_who_came_back(self):
        # Arrange
        self.lists.replace_filters(self.conversation, GERMANY)

        # Act
        change = self.lists.replace_filters(self.conversation, NO_FILTERS)

        # Assert
        self.assertEqual(change["restored"], ["A1", "A3"])
        self.assertEqual(change["hidden"], [])
        self.assertEqual(change["passing_again"], [])

    def test_only_people_who_pass_come_back(self):
        # Arrange
        self.put(located(1, "US"), located(2), located(5, "FR"))
        self.apply(GERMANY)

        # Act
        self.apply(GERMANY_OR_US)

        # Assert
        self.assertEqual(self.listed(), ["A1", "A2"])
        self.assertTrue(self.entry("A5").is_hidden)

    def test_several_changes_do_not_count_as_messages(self):
        # Arrange: each Apply writes its line into the chat.
        self.apply(GERMANY)
        self.apply(SearchFilters(countries=("FR",)))
        self.apply(SearchFilters(countries=("ES",)))

        # Act
        self.apply(NO_FILTERS)

        # Assert
        self.assertEqual(self.listed(), ["A1", "A2", "A3", "A4"])

    @override_settings(**MODEL_SETTINGS)
    def test_a_line_that_starts_a_refill_turn_is_no_message_either(self):
        # Arrange: the turns the two changes start end at once.
        for filters in (GERMANY, NO_FILTERS):
            # Act
            with patch(DELAY):
                result = self.service.update_filters(
                    self.conversation, filters.as_dict()
                )
            self.assertEqual(result["refill"], "started")
            self.conversation.executions.update(status="SUCCEEDED")

        # Assert
        self.assertEqual(self.listed(), ["A1", "A2", "A3", "A4"])

    def test_a_removal_by_hand_is_no_message(self):
        # Arrange
        self.apply(GERMANY)
        self.service.remove_person(self.conversation, "A2")

        # Act
        self.apply(NO_FILTERS)

        # Assert
        self.assertEqual(self.listed(), ["A1", "A3", "A4"])

    def test_after_any_typed_message_people_stay_hidden(self):
        # A typed copy of the server's own line is a message too.
        for text in ("thanks", "Filters changed: none", "Only lab heads please"):
            with self.subTest(text=text):
                # Arrange
                self.lists.set_list(
                    self.conversation,
                    [{"openalex_id": f"A{i}", "reason": "x"} for i in range(1, 5)],
                    read_version=10**6,
                )
                self.apply(GERMANY)
                self.type(text)

                # Act
                self.apply(NO_FILTERS)

                # Assert
                self.assertEqual(self.listed(), ["A2", "A4"])
                self.assertEqual(self.passing_again(), ["A1", "A3"])

    def test_waiting_longer_does_not_undo_the_recheck(self):
        # Arrange
        self.apply(GERMANY)
        self.type("thanks")
        self.apply(NO_FILTERS)

        # Act: two more changes, with nothing typed since the first lift.
        self.apply(GERMANY)
        self.apply(NO_FILTERS)

        # Assert
        self.assertEqual(self.listed(), ["A2", "A4"])

    def test_only_messages_since_a_person_was_hidden_count(self):
        # Arrange: A1 and A3 hidden before the message, A2 and A4 after it.
        self.apply(GERMANY)
        self.type("thanks")
        self.apply(SearchFilters(countries=("FR",)))

        # Act
        self.apply(NO_FILTERS)

        # Assert
        self.assertEqual(self.listed(), ["A2", "A4"])

    def test_judged_people_come_back_at_once_the_next_time(self):
        # Arrange: the agent put A1 back after the message.
        self.apply(GERMANY)
        self.type("thanks")
        self.apply(NO_FILTERS)
        self.set_list("A1", "A2", "A4")

        # Act
        self.apply(GERMANY)
        self.apply(NO_FILTERS)

        # Assert
        self.assertEqual(self.listed(), ["A1", "A2", "A4"])
        self.assertEqual(self.passing_again(), ["A3"])

    def test_people_the_agent_hid_come_back_with_apply(self):
        # Arrange
        self.agent_filters("DE")

        # Act
        self.apply(NO_FILTERS)

        # Assert
        self.assertEqual(self.listed(), ["A1", "A2", "A3", "A4"])


class ListCapTests(HiddenPeopleTestCase):
    def _refill_past_the_cap(self):
        """100 people of whom 40 are hidden and replaced by 40 others."""
        german = [located(i) for i in range(1, 61)]
        american = [located(i, "US") for i in range(101, 141)]
        self.put(*american[:20], *german, *american[20:])
        self.apply(GERMANY)
        more = [located(i) for i in range(201, 241)]
        self.put(*german, *more)

    def test_past_the_cap_the_lowest_in_the_saved_order_are_hidden(self):
        # Arrange: the first 20 of the hidden ones lead the saved order; the
        # others' places are 81 to 100, ahead of the last 20 newcomers.
        self._refill_past_the_cap()

        # Act
        self.apply(NO_FILTERS)

        # Assert
        people = self.listed()
        self.assertEqual(len(people), MAX_LIST_PEOPLE)
        self.assertEqual(
            people,
            [f"A{i}" for i in range(101, 121)]
            + [f"A{i}" for i in range(1, 61)]
            + [f"A{i}" for i in range(121, 141)],
        )

    def test_people_the_cap_hid_come_back_when_there_is_room(self):
        # Arrange
        self._refill_past_the_cap()
        self.apply(NO_FILTERS)

        # Act
        self.apply(GERMANY)

        # Assert
        self.assertEqual(
            self.listed(),
            [f"A{i}" for i in (*range(1, 61), *range(201, 241))],
        )

    def test_the_list_may_exceed_the_number_asked_for(self):
        # Arrange: 25 listed, 15 hidden, refilled to 25.
        self.put(
            *(located(i, "US") for i in range(101, 116)),
            *(located(i) for i in range(1, 11)),
        )
        self.apply(GERMANY)
        self.put(*(located(i) for i in range(1, 26)))

        # Act
        self.apply(NO_FILTERS)

        # Assert
        self.assertEqual(len(self.listed()), 40)


class SavedOrderTests(HiddenPeopleTestCase):
    def test_set_list_leaves_hidden_people_and_their_places_alone(self):
        # Arrange
        self.apply(GERMANY)

        # Act: the agent reorders the two and adds two more.
        self.lists.record_candidates(self.conversation, [located(5), located(6)])
        self.set_list(
            {"openalex_id": "A5", "reason": "New."},
            "A4",
            {"openalex_id": "A6", "reason": "New."},
            "A2",
        )
        while_hidden = self.listed()
        self.apply(NO_FILTERS)

        # Assert: first and third before, first and third again.
        self.assertEqual(while_hidden, ["A5", "A4", "A6", "A2"])
        self.assertEqual(self.listed(), ["A1", "A5", "A3", "A4", "A6", "A2"])

    def test_a_shorter_list_does_not_move_hidden_people_up_or_delete_them(self):
        # Arrange
        self.put(located(2), located(4), located(5), located(1, "US"))
        self.apply(GERMANY)

        # Act
        self.set_list("A2")
        self.lists.record_candidates(
            self.conversation, [located(i) for i in range(6, 9)]
        )
        self.set_list(
            "A2", *({"openalex_id": f"A{i}", "reason": "New."} for i in range(6, 9))
        )
        self.apply(NO_FILTERS)

        # Assert: fourth before, fourth again.
        self.assertEqual(self.listed(), ["A2", "A6", "A7", "A1", "A8"])

    def test_emptying_the_list_keeps_the_hidden_people(self):
        # Arrange
        self.apply(GERMANY)

        # Act
        self.set_list()
        self.apply(NO_FILTERS)

        # Assert
        self.assertEqual(self.listed(), ["A1", "A3"])

    def test_the_rank_shown_is_the_position_among_shown_people(self):
        # Arrange
        self.apply(GERMANY)

        # Act
        api = self.lists.representation(self.conversation)["people"]
        agent = self.lists.read(self.conversation)["people"]
        rows = list(csv.reader(io.StringIO(self.lists.export_csv(self.conversation))))
        one = self.lists.person(self.conversation, "A4")

        # Assert
        self.assertEqual([p["rank"] for p in api], [1, 2])
        self.assertEqual([p["rank"] for p in agent], [1, 2])
        self.assertEqual([row[0] for row in rows[1:]], ["1", "2"])
        self.assertEqual(one["rank"], 2)

    def test_removing_someone_keeps_the_order_and_closes_up_the_shown_ranks(self):
        # Arrange
        self.apply(GERMANY)

        # Act
        self.lists.remove_person(self.conversation, "A2")

        # Assert
        people = self.lists.representation(self.conversation)["people"]
        self.assertEqual([(p["rank"], p["openalex_id"]) for p in people], [(1, "A4")])
        self.apply(NO_FILTERS)
        self.assertEqual(self.listed(), ["A1", "A3", "A4"])

    def test_keeping_the_list_as_it_is_around_hidden_people_changes_nothing(self):
        # Arrange
        self.apply(GERMANY)
        version = self.lists.summary(self.conversation)["version"]

        # Act
        result = self.set_list("A2", "A4")

        # Assert
        self.assertFalse(result["changed"])
        self.assertEqual(self.lists.summary(self.conversation)["version"], version)


class AgentTests(HiddenPeopleTestCase):
    def test_set_filters_hides_and_restores_nobody(self):
        # Arrange
        hidden = self.agent_filters("DE")

        # Act
        lifted = self.agent_filters()

        # Assert
        self.assertEqual(hidden["hidden"], ["A1", "A3"])
        self.assertEqual(hidden["passing_again"], [])
        self.assertEqual(lifted["hidden"], [])
        self.assertEqual(self.listed(), ["A2", "A4"])
        self.assertEqual(lifted["count"], 2)
        self.assertEqual(
            lifted["passing_again"][0],
            {
                "openalex_id": "A1",
                "name": "Person1 Placeholder",
                "institution": "Institute 1",
                "country": "US",
                "reason": "Why A1.",
            },
        )
        self.assertEqual(
            [row["openalex_id"] for row in lifted["passing_again"]], ["A1", "A3"]
        )

    def test_the_agent_puts_people_back_without_reason_or_search(self):
        # Arrange: not even the record of the search that found them is left.
        self.agent_filters("DE")
        self.agent_filters()
        self.conversation.recruiting_candidates.all().delete()
        tools = _tools(RecruitingListToolset(conversation=self.conversation))

        # Act
        result = tools[SET_LIST](
            {
                "brief": "Protein chemists.",
                "people": [{"openalex_id": i} for i in ("A2", "A3", "A4")],
            }
        )

        # Assert
        self.assertEqual(result["added"], ["A3"])
        self.assertEqual(result["dropped"], [])
        self.assertTrue(result["changed"])
        self.assertNotIn("notes", result)
        self.assertEqual(self.listed(), ["A2", "A3", "A4"])
        self.assertEqual(self.entry("A3").reason, "Why A3.")
        # A1, left out, is still there to come back.
        self.assertEqual(self.passing_again(), ["A1"])

    def test_the_agent_may_reword_the_reason_of_someone_it_puts_back(self):
        # Arrange
        self.agent_filters("DE")
        self.agent_filters()

        # Act
        self.set_list({"openalex_id": "A1", "reason": "Leads a lab."}, "A2", "A4")

        # Assert
        self.assertEqual(self.entry("A1").reason, "Leads a lab.")
        self.assertEqual(self.listed(), ["A1", "A2", "A4"])

    def test_the_agent_cannot_put_back_someone_who_fails(self):
        # Arrange
        self.agent_filters("DE")

        # Act
        result = self.set_list("A1", "A2", "A4")

        # Assert
        self.assertIn("A1 does not pass the search's filters", result["notes"][0])
        self.assertEqual(self.listed(), ["A2", "A4"])
        self.assertTrue(self.entry("A1").is_hidden)

    def test_a_later_search_that_finds_a_hidden_person_passing_lets_them_back(self):
        # Arrange: A7's author record could not be read when they were listed.
        self.put(located(2), person(7))
        self.agent_filters("DE")
        RecruitingListEntry.objects.filter(openalex_id="A7").update(
            email=EMAIL, email_source_url=SOURCE, email_status=FOUND
        )

        # Act
        self.lists.record_candidates(self.conversation, [located(7)])
        self.set_list("A2", "A7")

        # Assert
        self.assertEqual(self.listed(), ["A2", "A7"])
        entry = self.entry("A7")
        self.assertEqual(entry.sector, "academia")
        self.assertEqual((entry.reason, entry.email), ("Why A7.", EMAIL))

    def test_read_list_gives_the_people_who_need_a_recheck(self):
        # Arrange
        self.apply(GERMANY)
        self.type("Only lab heads please")
        self.apply(GERMANY_OR_US)

        # Act
        result = self.lists.read(self.conversation)

        # Assert
        self.assertEqual([p["openalex_id"] for p in result["people"]], ["A2", "A4"])
        self.assertEqual(result["count"], 2)
        row = result["passing_again"][0]
        self.assertEqual((row["openalex_id"], row["reason"]), ("A1", "Why A1."))
        self.assertEqual(row["key_papers"][0], "Paper 1.1")
        self.assertNotIn("rank", row)

    def test_read_list_says_nothing_of_hidden_people_who_fail(self):
        # Arrange
        self.apply(GERMANY)

        # Act
        result = self.lists.read(self.conversation)

        # Assert
        self.assertEqual(result["passing_again"], [])
        self.assertNotIn("Person1", json.dumps(result))

    @override_settings(**MODEL_SETTINGS)
    def test_the_turn_apply_starts_can_recheck_and_put_people_back(self):
        # Arrange
        self.apply(GERMANY)
        self.type("Only lab heads please")
        with patch(DELAY):
            self.service.update_filters(self.conversation, NO_FILTERS.as_dict())
        provider = FakeProvider(
            [
                tool_turn("c1", READ_LIST, {}),
                tool_turn(
                    "c2",
                    SET_LIST,
                    {
                        "brief": "Lab heads.",
                        "people": [{"openalex_id": i} for i in ("A1", "A2", "A4")],
                    },
                ),
                text_turn("Put one back."),
            ]
        )

        # Act
        RecruitingChatService(
            provider=provider,
            oa_client=FakeOpenAlex(),
            web_search_client=Mock(configured=False),
            screening_service=Mock(rejects=Mock(return_value=False)),
        ).run_turn(self.conversation.executions.get().id)

        # Assert
        self.assertEqual(self.listed(), ["A1", "A2", "A4"])
        self.assertIsNone(self.unread())

    def test_results_stay_under_the_tool_result_cap(self):
        # Arrange: long reasons, in a script JSON escapes to six bytes a letter.
        reason = "中" * 290
        people = [located(i, "US") for i in range(1, MAX_LIST_PEOPLE + 1)]
        self.lists.record_candidates(self.conversation, people)
        self.set_list(
            *({"openalex_id": p["openalex_id"], "reason": reason} for p in people)
        )
        self.agent_filters("DE")

        # Act
        lifted = self.agent_filters()
        read = self.lists.read(self.conversation)

        # Assert
        for result in (lifted, read):
            self.assertLess(len(json.dumps(result)), MAX_TOOL_RESULT_BYTES)
            self.assertTrue(result["passing_again"])
            self.assertIn("shortened", result["notes"][0])


class UnreadChangeTests(HiddenPeopleTestCase):
    def test_a_change_that_restores_someone_must_be_read(self):
        # Arrange: the agent hid and lifted, so Apply keeps the filters as they
        # are and only restores.
        self.agent_filters("DE")
        self.agent_filters()
        self.assertIsNone(self.unread())

        # Act
        change = self.lists.replace_filters(self.conversation, NO_FILTERS)

        # Assert
        self.assertFalse(change["changed"])
        self.assertEqual(change["restored"], ["A1", "A3"])
        self.assertEqual(
            self.unread(), self.lists.summary(self.conversation)["version"]
        )

    def test_a_change_that_moves_nobody_works_as_before(self):
        # Arrange
        version = self.lists.summary(self.conversation)["version"]

        # Act: new filters, then the same ones again.
        first = self.lists.replace_filters(self.conversation, GERMANY_OR_US)
        unread = self.unread()
        self.lists.replace_filters(self.conversation, GERMANY_OR_US)

        # Assert
        self.assertEqual((first["hidden"], first["restored"]), ([], []))
        self.assertEqual(unread, version + 1)
        self.assertEqual(self.unread(), unread)
        self.assertEqual(self.lists.summary(self.conversation)["version"], version + 2)
        self.assertEqual(self.listed(), ["A1", "A2", "A3", "A4"])

    def test_the_agents_own_changes_need_no_read(self):
        # Act
        self.agent_filters("DE")

        # Assert
        self.assertIsNone(self.unread())


class InvisibleTests(HiddenPeopleTestCase):
    def setUp(self):
        super().setUp()
        self.apply(GERMANY)

    def assert_nothing_of_hidden_people(self, body):
        for text in ("Person1 ", "Person3 ", '"A1"', '"A3"', "/A1", "/A3"):
            self.assertNotIn(text, body)

    def test_list_counts_and_csv_leave_hidden_people_out(self):
        # Act
        data = self.service.get_list(self.conversation)
        chat = self.service.representation(self.conversation)
        exported = self.service.export_csv(self.conversation)

        # Assert
        self.assertEqual(data["count"], 2)
        self.assertEqual(chat["list"]["count"], 2)
        self.assertFalse(data["more_people"])
        self.assertEqual(data["removed"], [])
        self.assertEqual(len(exported.strip().splitlines()), 3)
        self.assert_nothing_of_hidden_people(json.dumps(data, default=str))
        self.assert_nothing_of_hidden_people(json.dumps(chat, default=str))
        self.assert_nothing_of_hidden_people(exported)

    def test_a_hidden_person_cannot_be_removed(self):
        # Act
        removed = self.service.remove_person(self.conversation, "A1")

        # Assert
        self.assertIsNone(removed)
        self.assertFalse(RecruitingListEntry.all_objects.filter(is_removed=True))

    def test_a_hidden_persons_email_cannot_be_looked_up(self):
        # Arrange
        enqueue, lookup = Mock(), Mock()
        contacts = RecruitingContactService(
            events=Mock(), enqueue=enqueue, lookup=lookup
        )

        # Act
        requested = contacts.request_lookup(self.conversation, "A1")
        found = contacts.find_emails(self.conversation, ["A1"])

        # Assert
        self.assertIsNone(requested)
        self.assertEqual(
            found["people"],
            [{"openalex_id": "A1", "name": "", "email_status": "not_on_list"}],
        )
        enqueue.assert_not_called()
        lookup.find.assert_not_called()

    def test_a_person_hidden_while_their_lookup_is_queued_is_still_looked_up(self):
        # Arrange: Apply lands between marking A2 and queueing the lookup.
        enqueue = Mock(
            side_effect=lambda _id: self.apply(SearchFilters(countries=("FR",)))
        )
        contacts = RecruitingContactService(events=Mock(), enqueue=enqueue)

        # Act
        result = contacts.request_lookup(self.conversation, "A2")

        # Assert
        self.assertIsNone(result)
        enqueue.assert_called_once_with(self.entry("A2").id)


@override_settings(**MODEL_SETTINGS, RESEARCH_AI_RECRUITING_OPEN=True)
class FreeAccountTests(APITestCase):
    """A free account: A1 to A3 hidden in the first turn, A4 to A9 shown."""

    def setUp(self):
        self.free = _user("free")
        onboard_recruiter(self.free)
        self.client.force_authenticate(self.free)
        self.service = RecruitingChatService()
        self.conversation = self.service.create_conversation(self.free, title="Chem")
        self.service.engine.conversations.add_human_message(
            self.conversation, "Hiring a protein chemist"
        )
        self.lists = self.service.lists
        people = [located(i, "US") for i in range(1, 4)]
        people += [located(i) for i in range(4, 10)]
        self.lists.record_candidates(self.conversation, people)
        self.lists.set_list(
            self.conversation,
            [{"openalex_id": p["openalex_id"], "reason": "Fits."} for p in people],
        )
        self.lists.apply_brief_filters(self.conversation, {"countries": ("DE",)})
        self.url = f"{CHATS_URL}{self.conversation.id}/"

    def assert_nothing_of_hidden_people(self, body):
        for number in (1, 2, 3):
            self.assertNotIn(f"Person{number} ", body)
            self.assertNotIn(f'"A{number}"', body)

    def test_the_top_five_are_of_the_people_shown(self):
        # Act
        listed_people = self.client.get(f"{self.url}list/")
        chat = self.client.get(self.url)
        exported = self.client.get(f"{self.url}list/export/")

        # Assert
        self.assertEqual(
            [(p["rank"], p["openalex_id"]) for p in listed_people.data["people"]],
            [(i, f"A{i + 3}") for i in range(1, FREE_VISIBLE_PEOPLE + 1)],
        )
        self.assertEqual(listed_people.data["count"], FREE_VISIBLE_PEOPLE)
        self.assertEqual(chat.data["list"]["count"], FREE_VISIBLE_PEOPLE)
        self.assertTrue(listed_people.data["more_people"])
        for response in (listed_people, chat, exported):
            self.assert_nothing_of_hidden_people(response.content.decode())

    def test_hidden_people_are_not_more_people(self):
        # Arrange: five shown, three hidden.
        self.lists.set_list(
            self.conversation, [{"openalex_id": f"A{i}"} for i in range(4, 9)]
        )

        # Act
        data = self.client.get(f"{self.url}list/").data

        # Assert
        self.assertEqual(data["count"], FREE_VISIBLE_PEOPLE)
        self.assertFalse(data["more_people"])

    def test_a_hidden_person_is_not_found_on_the_person_routes(self):
        # Act
        removed = self.client.delete(f"{self.url}list/people/A1/")
        email = self.client.post(f"{self.url}list/people/A1/email/")

        # Assert: the email route needs the pass, whoever it is for.
        self.assertEqual(removed.status_code, 404)
        self.assertEqual(email.status_code, 403)

    def test_hidden_people_use_up_none_of_the_free_places(self):
        # Act
        self.client.delete(f"{self.url}list/people/A4/")
        data = self.client.get(f"{self.url}list/").data

        # Assert
        self.assertEqual(
            [p["openalex_id"] for p in data["people"]], ["A5", "A6", "A7", "A8"]
        )

    def test_a_pass_shows_hidden_people_to_nobody_either(self):
        # Arrange
        RecruitingAccessService.mark_full_access(self.conversation, create=False)

        # Act
        response = self.client.get(f"{self.url}list/")

        # Assert
        self.assertEqual(response.data["count"], 6)
        self.assert_nothing_of_hidden_people(response.content.decode())

    def test_the_agent_is_told_to_keep_passing_people_to_itself(self):
        # Arrange
        access = RecruitingAccessService()

        def shown_limit():
            return access.visibility(self.conversation).limit

        tools = {
            **_tools(
                RecruitingFilterToolset(
                    conversation=self.conversation, shown_limit=shown_limit
                )
            ),
            **_tools(
                RecruitingListToolset(
                    conversation=self.conversation, shown_limit=shown_limit
                )
            ),
        }

        # Act
        results = [tools[SET_FILTERS]({"countries": []}), tools[READ_LIST]({})]

        # Assert
        for result in results:
            self.assertEqual(len(result["passing_again"]), 3)
            self.assertIn("anyone in passing_again", " ".join(result["notes"]))

    def test_a_turn_sends_the_browser_nothing_of_the_people_it_was_given(self):
        # Arrange
        with patch(DELAY):
            execution = self.service.submit_message(self.conversation, "Anywhere")
        # The second message may not set filters; lift it as the first turn would.
        self.lists.apply_brief_filters(self.conversation, {"countries": ()})
        RecruitingChatService(
            provider=FakeProvider(
                [
                    tool_turn("c1", READ_LIST, {}),
                    text_turn("Done.", thinking="Person1 Placeholder passes again."),
                ]
            ),
            oa_client=FakeOpenAlex(),
            web_search_client=Mock(configured=False),
            screening_service=Mock(rejects=Mock(return_value=False)),
        ).run_turn(execution.id)

        # Act
        response = self.client.get(self.url)

        # Assert
        self.assertEqual(response.data["executions"][-1]["status"], "SUCCEEDED")
        self.assert_nothing_of_hidden_people(response.content.decode())


class MigrationReverseTests(HiddenPeopleTestCase):
    def test_going_back_deletes_the_hidden_and_closes_up_the_ranks(self):
        # Arrange
        migration = importlib.import_module(
            "research_ai.migrations.0047_recruiting_hidden_people"
        )
        self.put(*(located(i, "US" if i == 12 else "DE") for i in range(11, 16)))
        self.lists.remove_person(self.conversation, "A14")
        self.apply(GERMANY)

        # Act
        with connection.cursor() as cursor:
            for statement in migration.RESTORE_OLD_LISTS:
                cursor.execute(statement)

        # Assert
        self.assertEqual(
            list(
                RecruitingListEntry.all_objects.order_by("rank").values_list(
                    "openalex_id", "rank"
                )
            ),
            [("A11", 1), ("A13", 2), ("A15", 3), ("A14", None)],
        )
