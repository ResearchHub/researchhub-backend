"""Free-account limits: searches, follow-ups, visible people, full access."""

import csv
import io
import json
import threading
from datetime import timedelta
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from research_ai.models import (
    AgentConversation,
    AgentExecution,
    RecruitingList,
    RecruitingListEntry,
    RecruitingPass,
)
from research_ai.services.agent.types import TextStreamDelta, ThinkingStreamDelta
from research_ai.services.notebook_chat.streaming import (
    ITEM_NARRATION,
    NotebookStreamBuffer,
)
from research_ai.services.recruiting_chat.access_service import (
    RecruitingAccessService,
)
from research_ai.services.recruiting_chat.filter_tools import (
    SET_FILTERS,
    RecruitingFilterToolset,
)
from research_ai.services.recruiting_chat.limits import (
    FOLLOWUP_LIMIT_CODE,
    PASS_ENDED_CODE,
    SEARCH_LIMIT_CODE,
    RecruitingLimitError,
)
from research_ai.services.recruiting_chat.list_tools import (
    READ_LIST,
    SET_LIST,
    RecruitingListToolset,
)
from research_ai.services.recruiting_chat.service import RecruitingChatService
from research_ai.services.recruiting_chat.workflow import RecruitingWorkflow
from research_ai.tests.agent.persistence_test_helpers import (
    FakeProvider,
    text_turn,
)
from research_ai.tests.notebook_chat.test_people_search_tools import FakeOpenAlex
from research_ai.tests.recruiting_chat.helpers import onboard_recruiter
from research_ai.tests.recruiting_chat.test_recruiting_chat_views import (
    CHATS_URL,
    MODEL_SETTINGS,
)
from research_ai.tests.recruiting_chat.test_recruiting_list_filters import located

ACCESS_URL = "/api/research_ai/recruiting/access/"
ADMISSION = "research_ai.services.notebook_chat.service.atomic_turn_admission"
DELAY = "research_ai.tasks.run_notebook_chat_turn_task.delay"
LIST_SIZE = 8
HIDDEN = [f"A{i}" for i in range(6, LIST_SIZE + 1)]
HIDDEN_NAMES = [f"Person{i} Placeholder" for i in range(6, LIST_SIZE + 1)]


def _user(name, **fields):
    return get_user_model().objects.create_user(
        username=f"{name}@researchhub_test.com",
        email=f"{name}@researchhub_test.com",
        **fields,
    )


def _chat(user, *messages, people=0, removed=False):
    """A recruiting chat of ``user`` with ``messages`` and a list of ``people``."""
    service = RecruitingChatService()
    conversation = service.create_conversation(user, title="Protein chemists")
    for text in messages:
        service.engine.conversations.add_human_message(conversation, text)
    if people:
        found = [located(i) for i in range(1, people + 1)]
        service.lists.record_candidates(conversation, found)
        service.lists.set_list(
            conversation,
            [{"openalex_id": p["openalex_id"], "reason": "Fits."} for p in found],
        )
    if removed:
        conversation.is_removed = True
        conversation.save(update_fields=["is_removed"])
    return conversation


def _full_access(conversation):
    RecruitingList.objects.filter(conversation=conversation).update(
        full_access_at=timezone.now()
    )


@override_settings(**MODEL_SETTINGS, RESEARCH_AI_RECRUITING_OPEN=True)
class FreeLimitsApiTests(APITestCase):
    def setUp(self):
        self.free = _user("free")
        onboard_recruiter(self.free)
        self.client.force_authenticate(self.free)

    def _send(self, conversation, text="Hiring a protein chemist"):
        with patch(DELAY) as delay, patch(ADMISSION) as admission:
            response = self.client.post(
                f"{CHATS_URL}{conversation.id}/messages/",
                {"message": text},
                format="json",
            )
        return response, admission, delay

    # -- searches ---------------------------------------------------------

    def test_plan_counts_briefed_chats_including_deleted_ones(self):
        # Arrange: one briefed chat, one deleted briefed chat, one empty chat.
        _chat(self.free, "Brief one")
        _chat(self.free, "Brief two", removed=True)
        _chat(self.free)

        # Act
        plan = self.client.get(ACCESS_URL).data["plan"]

        # Assert
        self.assertEqual(plan["free_searches"], 2)
        self.assertEqual(plan["free_searches_left"], 0)
        self.assertFalse(plan["can_start_search"])
        self.assertEqual((plan["free_visible_people"], plan["free_followups"]), (5, 3))

    def test_an_empty_chat_does_not_count_as_a_search(self):
        # Arrange
        _chat(self.free)
        _chat(self.free)

        # Act
        plan = self.client.get(ACCESS_URL).data["plan"]

        # Assert
        self.assertEqual(plan["free_searches_left"], 2)
        self.assertTrue(plan["can_start_search"])

    def test_chats_made_while_extended_count(self):
        # Arrange: two briefs sent under a pass that has since ended.
        RecruitingPass.objects.create(
            user=self.free,
            starts_at=timezone.now() - timedelta(days=40),
            expires_at=timezone.now() - timedelta(days=10),
        )
        _chat(self.free, "Brief one")
        _chat(self.free, "Brief two")

        # Act
        plan = self.client.get(ACCESS_URL).data["plan"]

        # Assert
        self.assertEqual(plan["free_searches_left"], 0)

    def test_a_third_brief_is_refused_before_any_turn_or_budget(self):
        # Arrange
        _chat(self.free, "Brief one")
        _chat(self.free, "Brief two")
        third = _chat(self.free)

        # Act
        response, admission, delay = self._send(third)

        # Assert
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["code"], SEARCH_LIMIT_CODE)
        self.assertTrue(response.data["detail"])
        admission.assert_not_called()
        delay.assert_not_called()
        self.assertFalse(AgentExecution.objects.filter(conversation=third).exists())
        self.assertFalse(third.chat_messages.exists())

    def test_an_empty_chat_with_no_searches_left_says_so(self):
        # Arrange
        _chat(self.free, "Brief one")
        _chat(self.free, "Brief two")
        empty = _chat(self.free)

        # Act
        access = self.client.get(f"{CHATS_URL}{empty.id}/").data["access"]

        # Assert
        self.assertEqual(
            access,
            {"can_send": False, "reason": "search_limit", "followups_left": 3},
        )

    def test_the_second_brief_is_allowed(self):
        # Arrange
        _chat(self.free, "Brief one")
        second = _chat(self.free)

        # Act
        response, _admission, _delay = self._send(second)

        # Assert
        self.assertEqual(response.status_code, 202)
        self.assertTrue(AgentExecution.objects.filter(conversation=second).exists())

    # -- follow-ups ---------------------------------------------------------

    def test_three_follow_ups_then_the_fifth_message_is_refused(self):
        # Arrange
        conversation = _chat(self.free, "Brief", "One", "Two")
        before = self.client.get(f"{CHATS_URL}{conversation.id}/").data["access"]

        # Act: the third follow-up is allowed, the fourth is not.
        third, _a, _d = self._send(conversation, "Three")
        AgentExecution.objects.filter(conversation=conversation).update(
            status=AgentExecution.Status.SUCCEEDED
        )
        after = self.client.get(f"{CHATS_URL}{conversation.id}/").data["access"]
        fourth, admission, delay = self._send(conversation, "Four")

        # Assert
        self.assertEqual(
            before, {"can_send": True, "reason": None, "followups_left": 1}
        )
        self.assertEqual(third.status_code, 202)
        self.assertEqual(
            after,
            {"can_send": False, "reason": "followup_limit", "followups_left": 0},
        )
        self.assertEqual(fourth.status_code, 403)
        self.assertEqual(fourth.data["code"], FOLLOWUP_LIMIT_CODE)
        admission.assert_not_called()
        delay.assert_not_called()
        self.assertEqual(conversation.chat_messages.count(), 4)

    # -- pass ended -------------------------------------------------------

    def test_a_full_access_chat_is_locked_once_the_pass_has_ended(self):
        # Arrange
        conversation = _chat(self.free, "Brief", people=LIST_SIZE)
        _full_access(conversation)

        # Act
        access = self.client.get(f"{CHATS_URL}{conversation.id}/").data["access"]
        listed = self.client.get(f"{CHATS_URL}{conversation.id}/list/").data
        response, admission, _delay = self._send(conversation, "More please")
        csv_rows = self.client.get(f"{CHATS_URL}{conversation.id}/list/export/")

        # Assert: still whole and exportable, but no more turns.
        self.assertEqual(
            access, {"can_send": False, "reason": "pass_ended", "followups_left": None}
        )
        self.assertTrue(listed["full_access"])
        self.assertFalse(listed["more_people"])
        self.assertEqual(len(listed["people"]), LIST_SIZE)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["code"], PASS_ENDED_CODE)
        admission.assert_not_called()
        self.assertEqual(
            len(list(csv.reader(io.StringIO(csv_rows.content.decode())))),
            LIST_SIZE + 1,
        )


@override_settings(**MODEL_SETTINGS, RESEARCH_AI_RECRUITING_OPEN=True)
class HiddenPeopleTests(APITestCase):
    """No route shows a free account a hidden person or how many there are."""

    def setUp(self):
        self.free = _user("free")
        onboard_recruiter(self.free)
        self.client.force_authenticate(self.free)
        self.conversation = _chat(self.free, "Brief", people=LIST_SIZE)
        self.url = f"{CHATS_URL}{self.conversation.id}/"

    def assert_no_hidden_people(self, body: str):
        for hidden in [*HIDDEN, *HIDDEN_NAMES]:
            self.assertNotIn(hidden, body)

    def test_list_get_shows_the_top_five_and_a_flag_only(self):
        # Act
        response = self.client.get(f"{self.url}list/")

        # Assert
        data = response.data
        self.assertEqual(
            [p["openalex_id"] for p in data["people"]], ["A1", "A2", "A3", "A4", "A5"]
        )
        self.assertEqual(data["count"], 5)
        self.assertFalse(data["full_access"])
        self.assertTrue(data["more_people"])
        self.assert_no_hidden_people(response.content.decode())
        self.assertNotIn(f'"count":{LIST_SIZE}', response.content.decode())

    def test_chat_summary_counts_only_the_visible_people(self):
        # Act
        response = self.client.get(self.url)

        # Assert
        self.assertEqual(response.data["list"]["count"], 5)
        self.assert_no_hidden_people(response.content.decode())

    def test_csv_holds_the_visible_people_only(self):
        # Act
        response = self.client.get(f"{self.url}list/export/")

        # Assert
        rows = list(csv.reader(io.StringIO(response.content.decode())))
        self.assertEqual(
            [row[1] for row in rows[1:]],
            [f"Person{i} Placeholder" for i in range(1, 6)],
        )
        self.assert_no_hidden_people(response.content.decode())

    def test_a_hidden_person_is_not_found_on_the_person_routes(self):
        # Act
        removed = self.client.delete(f"{self.url}list/people/A6/")
        email = self.client.post(f"{self.url}list/people/A6/email/")

        # Assert
        self.assertEqual(removed.status_code, 404)
        self.assertEqual(email.status_code, 403)  # email lookup needs the pass
        self.assertTrue(RecruitingListEntry.objects.filter(openalex_id="A6").exists())
        self.assertFalse(RecruitingListEntry.all_objects.filter(is_removed=True))

    def test_removing_a_visible_person_uses_up_a_place(self):
        # Act
        removed = self.client.delete(f"{self.url}list/people/A2/")
        listed = self.client.get(f"{self.url}list/")

        # Assert: A6 does not move up into view.
        self.assertEqual(removed.status_code, 200)
        self.assertEqual(removed.data["count"], 4)
        self.assertEqual(
            [p["openalex_id"] for p in listed.data["people"]], ["A1", "A3", "A4", "A5"]
        )
        self.assertEqual([p["openalex_id"] for p in listed.data["removed"]], ["A2"])
        self.assert_no_hidden_people(listed.content.decode())

    def test_five_removals_leave_nothing_visible(self):
        # Act
        for openalex_id in ("A1", "A2", "A3", "A4", "A5"):
            self.client.delete(f"{self.url}list/people/{openalex_id}/")
        listed = self.client.get(f"{self.url}list/")
        sixth = self.client.delete(f"{self.url}list/people/A6/")

        # Assert
        self.assertEqual(listed.data["people"], [])
        self.assertEqual(listed.data["count"], 0)
        self.assertTrue(listed.data["more_people"])
        self.assertEqual(sixth.status_code, 404)
        self.assert_no_hidden_people(listed.content.decode())

    def test_a_short_list_says_there_is_nobody_more(self):
        # Arrange
        short = _chat(self.free, people=3)

        # Act
        data = self.client.get(f"{CHATS_URL}{short.id}/list/").data

        # Assert
        self.assertEqual(data["count"], 3)
        self.assertFalse(data["more_people"])

    def test_filters_put_is_refused_with_the_pass_code(self):
        # Act
        response = self.client.put(
            f"{self.url}filters/", {"countries": ["DE"]}, format="json"
        )

        # Assert
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["code"], "recruiting_pass_required")

    def test_a_turn_keeps_reasoning_out_of_the_activity(self):
        # Arrange: a turn whose reasoning names a hidden person.
        with patch(DELAY):
            execution = RecruitingChatService().submit_message(
                self.conversation, "Anyone else?"
            )
        provider = FakeProvider(
            [text_turn("Updated the list.", thinking="Person7 Placeholder fits.")]
        )
        RecruitingChatService(
            provider=provider,
            oa_client=FakeOpenAlex(),
            web_search_client=Mock(configured=False),
        ).run_turn(execution.id)

        # Act
        body = self.client.get(self.url).content.decode()

        # Assert
        self.assertNotIn("Person7", body)
        self.assertNotIn('"thinking"', body)


@override_settings(**MODEL_SETTINGS)
class RedactionTests(TestCase):
    def setUp(self):
        self.free = _user("free")
        self.staff = _user("staff", is_staff=True)

    def _represent(self, user):
        conversation = _chat(user, "Brief", people=LIST_SIZE)
        engine = Mock()
        engine.representation.return_value = {
            "messages": [],
            "executions": [
                {
                    "id": 1,
                    "activity": [
                        {"type": "thinking", "text": "Person7 Placeholder fits."},
                        {"type": "narration", "text": "Looking closer."},
                        {
                            "type": "tool_call",
                            "tool": "get_author",
                            "detail": "Person7 Placeholder",
                        },
                        {
                            "type": "tool_call",
                            "tool": "get_author_works",
                            "sources": [{"title": "Paper 7.1", "url": "u"}],
                        },
                        {
                            "type": "tool_call",
                            "tool": "find_people",
                            "detail": "spike sorting",
                        },
                        {
                            "type": "tool_call",
                            "tool": SET_LIST,
                            "list_version": 3,
                        },
                    ],
                    "stream": {
                        "items": [
                            {"type": "thinking", "text": "Person8 Placeholder"},
                            {"type": "narration", "text": "Done"},
                        ]
                    },
                }
            ],
        }
        return RecruitingChatService(engine=engine).representation(conversation)

    def test_a_free_locked_chat_drops_reasoning_names_and_sources(self):
        # Act
        data = self._represent(self.free)

        # Assert
        body = json.dumps(data, default=str)
        self.assertNotIn("Person7", body)
        self.assertNotIn("Person8", body)
        self.assertNotIn("Paper 7.1", body)
        activity = data["executions"][0]["activity"]
        self.assertEqual(
            [item.get("type") for item in activity],
            ["narration", "tool_call", "tool_call", "tool_call", "tool_call"],
        )
        self.assertEqual(activity[3]["detail"], "spike sorting")
        self.assertEqual(activity[4]["list_version"], 3)
        self.assertEqual(data["executions"][0]["stream"]["items"][0]["text"], "Done")

    def test_an_extended_owner_keeps_the_full_activity(self):
        # Act
        data = self._represent(self.staff)

        # Assert
        activity = data["executions"][0]["activity"]
        self.assertEqual(activity[0]["type"], "thinking")
        self.assertEqual(activity[2]["detail"], "Person7 Placeholder")


class StreamThinkingTests(TestCase):
    def test_a_hidden_thinking_stream_carries_only_the_answer(self):
        # Arrange
        buffer = NotebookStreamBuffer(
            conversation_id=1,
            execution_id=1,
            store=Mock(),
            publisher=Mock(),
            hide_thinking=True,
        )

        # Act
        buffer.append(1, ThinkingStreamDelta(block_index=0, text="Person7"))
        buffer.append(1, TextStreamDelta(block_index=1, text="Updated."))

        # Assert
        self.assertEqual(
            [item["type"] for item in buffer.items.values()], [ITEM_NARRATION]
        )

    def test_the_recruiting_workflow_hides_thinking_only_on_a_locked_list(self):
        # Arrange
        free = _user("free")
        staff = _user("staff", is_staff=True)
        locked = _chat(free, "Brief", people=3)
        opened = _chat(free, "Brief", people=3)
        _full_access(opened)
        workflow = RecruitingWorkflow()

        # Act / Assert
        self.assertTrue(workflow.hides_thinking(locked))
        self.assertFalse(workflow.hides_thinking(opened))
        self.assertFalse(workflow.hides_thinking(_chat(staff, "Brief", people=3)))

    def test_the_engine_hands_the_hook_to_the_stream(self):
        # Arrange
        free = _user("free")
        conversation = _chat(free, "Brief", people=3)
        with patch(DELAY):
            execution = RecruitingChatService().submit_message(conversation, "More")
        engine = RecruitingChatService().engine

        # Act
        recorder = engine._publishing_recorder(Mock(), execution)

        # Assert
        self.assertTrue(recorder._stream.hide_thinking)


@override_settings(**MODEL_SETTINGS)
class FullAccessTests(TestCase):
    def setUp(self):
        self.free = _user("free")
        self.staff = _user("staff", is_staff=True)

    def test_an_extended_view_makes_the_list_full_access_for_good(self):
        # Arrange: built on a free account, then a pass is bought.
        conversation = _chat(self.free, "Brief", people=LIST_SIZE)
        passes = Mock()
        passes.is_extended.return_value = True
        RecruitingChatService(
            access_service=RecruitingAccessService(pass_service=passes)
        ).get_list(conversation)

        # Act: the pass ends.
        data = RecruitingChatService().get_list(conversation)

        # Assert
        self.assertTrue(data["full_access"])
        self.assertEqual(len(data["people"]), LIST_SIZE)

    def test_a_free_view_does_not(self):
        # Arrange
        conversation = _chat(self.free, "Brief", people=LIST_SIZE)

        # Act
        RecruitingChatService().get_list(conversation)

        # Assert
        self.assertIsNone(
            RecruitingList.objects.get(conversation=conversation).full_access_at
        )

    def test_an_extended_turn_on_a_new_chat_creates_a_full_access_list(self):
        # Arrange
        conversation = _chat(self.staff)

        # Act
        with patch(DELAY), self.captureOnCommitCallbacks(execute=True):
            RecruitingChatService().submit_message(conversation, "Brief")

        # Assert
        self.assertIsNotNone(
            RecruitingList.objects.get(conversation=conversation).full_access_at
        )

    def test_a_refused_send_raises_the_limit_error(self):
        # Arrange
        _chat(self.free, "One")
        _chat(self.free, "Two")
        conversation = _chat(self.free)

        # Act / Assert
        with self.assertRaises(RecruitingLimitError) as raised:
            RecruitingChatService().submit_message(conversation, "Brief")
        self.assertEqual(raised.exception.code, SEARCH_LIMIT_CODE)


class AgentToolLimitTests(TestCase):
    def setUp(self):
        self.free = _user("free")
        self.staff = _user("staff", is_staff=True)
        self.access = RecruitingAccessService()

    def _tool(self, toolset, name):
        return next(tool for tool in toolset.build_tools() if tool.name == name)

    def _set_filters(self, conversation):
        toolset = RecruitingFilterToolset(
            conversation=conversation,
            allowed=lambda: self.access.may_set_filters(conversation),
        )
        return self._tool(toolset, SET_FILTERS).handler({"countries": ["DE"]})

    def test_a_free_account_may_set_filters_in_the_first_turn_only(self):
        # Arrange
        first = _chat(self.free, "Brief")
        later = _chat(self.free, "Brief", "Follow-up")

        # Act
        allowed = self._set_filters(first)
        refused = self._set_filters(later)

        # Assert
        self.assertNotIn("error", allowed)
        self.assertEqual(refused["code"], "recruiting_filters_locked")
        self.assertIn("pass", refused["error"])
        self.assertEqual(
            RecruitingList.objects.filter(conversation=later).first(), None
        )

    def test_an_extended_account_may_always_set_filters(self):
        # Arrange
        conversation = _chat(self.staff, "Brief", "One", "Two")

        # Act / Assert
        self.assertNotIn("error", self._set_filters(conversation))

    def test_list_tools_tell_the_agent_how_much_the_recruiter_sees(self):
        # Arrange
        free_chat = _chat(self.free, "Brief", people=LIST_SIZE)
        staff_chat = _chat(self.staff, "Brief", people=LIST_SIZE)

        def notes(conversation, name):
            toolset = RecruitingListToolset(
                conversation=conversation,
                shown_limit=lambda: self.access.visibility(conversation).limit,
            )
            args = (
                {}
                if name == READ_LIST
                else {"brief": "Fits.", "people": [{"openalex_id": "A1"}]}
            )
            return " ".join(self._tool(toolset, name).handler(args).get("notes", []))

        # Act / Assert
        for name in (READ_LIST, SET_LIST):
            with self.subTest(tool=name):
                self.assertIn("ranked 1 to 5", notes(free_chat, name))
                self.assertIn("never say how many", notes(free_chat, name))
                self.assertNotIn("ranked 1 to", notes(staff_chat, name))


@override_settings(**MODEL_SETTINGS)
class ConcurrentBriefTests(TransactionTestCase):
    """Two briefs for the last free search, sent at once: one gets through."""

    def test_only_one_of_two_concurrent_briefs_takes_the_last_search(self):
        # Arrange
        free = _user("free")
        _chat(free, "Brief one")
        chats = [_chat(free), _chat(free)]
        barrier = threading.Barrier(2)
        outcomes = []

        def send(conversation):
            try:
                barrier.wait(timeout=5)
                RecruitingChatService().submit_message(conversation, "Brief")
                outcomes.append("sent")
            except RecruitingLimitError as error:
                outcomes.append(error.code)
            finally:
                connection.close()

        threads = [threading.Thread(target=send, args=(c,)) for c in chats]

        # Act
        with patch(DELAY):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)

        # Assert
        self.assertEqual(sorted(outcomes), ["recruiting_search_limit", "sent"])
        self.assertEqual(
            AgentConversation.objects.filter(user=free, chat_messages__isnull=False)
            .distinct()
            .count(),
            2,
        )
