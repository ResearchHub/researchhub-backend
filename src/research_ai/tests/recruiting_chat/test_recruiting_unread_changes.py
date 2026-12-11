"""Filter changes the agent has not seen: the ``set_list`` guard and the notice."""

from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from research_ai.models import AgentConversationMessage, RecruitingList
from research_ai.services.recruiting_chat.filters import SearchFilters
from research_ai.services.recruiting_chat.list_service import (
    UNREAD_CHANGE_ERROR,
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
from research_ai.tests.recruiting_chat.test_recruiting_chat_service import (
    MODEL_SETTINGS,
)
from research_ai.tests.recruiting_chat.test_recruiting_list_filters import (
    GERMANY,
    listed,
    located,
)

ADMISSION = "research_ai.services.notebook_chat.service.atomic_turn_admission"
DELAY = "research_ai.tasks.run_notebook_chat_turn_task.delay"
NOTE = "[Server note, not from the recruiter:"
FRANCE = SearchFilters(countries=("FR",))


def rows(*indexes):
    return [{"openalex_id": f"A{i}", "reason": "Fits."} for i in indexes]


class UnreadChangeTestCase(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="recruiter@researchhub_test.com",
            email="recruiter@researchhub_test.com",
            is_staff=True,
        )
        self.conversation = RecruitingChatService().create_conversation(self.user)
        self.lists = RecruitingListService()
        # A1 and A3 are in Germany, A2 in the United States.
        self.lists.record_candidates(
            self.conversation, [located(1), located(2, "US"), located(3)]
        )
        self.lists.set_list(self.conversation, rows(1, 2))

    def unread(self):
        return RecruitingList.objects.get(
            conversation=self.conversation
        ).unread_change_version


class SetListGuardTests(UnreadChangeTestCase):
    def tools(self):
        """One turn's list tools."""
        toolset = RecruitingListToolset(conversation=self.conversation)
        return {tool.name: tool.handler for tool in toolset.build_tools()}

    def test_set_list_is_refused_until_the_changed_list_is_read(self):
        # Arrange
        self.lists.replace_filters(self.conversation, GERMANY)
        tools = self.tools()

        # Act
        refused = tools[SET_LIST]({"brief": "Protein chemists.", "people": rows(3)})
        listed_after_refusal = listed(self.conversation)
        tools[READ_LIST]({})
        accepted = tools[SET_LIST]({"brief": "Protein chemists.", "people": rows(1, 3)})

        # Assert
        self.assertEqual(refused, {"error": UNREAD_CHANGE_ERROR})
        self.assertEqual(listed_after_refusal, ["A1"])
        self.assertTrue(accepted["changed"])
        self.assertCountEqual(listed(self.conversation), ["A1", "A3"])
        self.assertIsNone(self.unread())

    def test_a_read_in_an_earlier_turn_does_not_count(self):
        # Arrange
        self.lists.replace_filters(self.conversation, GERMANY)
        self.tools()[READ_LIST]({})

        # Act
        result = self.tools()[SET_LIST](
            {"brief": "Protein chemists.", "people": rows(3)}
        )

        # Assert
        self.assertEqual(result, {"error": UNREAD_CHANGE_ERROR})

    def test_a_read_before_the_change_does_not_count(self):
        # Arrange: a stopped turn's worker read, then the recruiter applied.
        tools = self.tools()
        tools[READ_LIST]({})
        self.lists.replace_filters(self.conversation, GERMANY)

        # Act
        result = tools[SET_LIST]({"brief": "Protein chemists.", "people": rows(3)})

        # Assert
        self.assertEqual(result, {"error": UNREAD_CHANGE_ERROR})
        self.assertIsNotNone(self.unread())

    def test_a_read_list_kept_as_it_was_also_settles_the_change(self):
        # Arrange
        self.lists.replace_filters(self.conversation, GERMANY)
        tools = self.tools()
        tools[READ_LIST]({})

        # Act
        result = tools[SET_LIST](
            {"brief": "Protein chemists.", "people": [{"openalex_id": "A1"}]}
        )

        # Assert
        self.assertFalse(result["changed"])
        self.assertIsNone(self.unread())

    def test_a_call_that_lists_nobody_it_was_given_leaves_the_change_unread(self):
        # Arrange
        self.lists.replace_filters(self.conversation, GERMANY)
        tools = self.tools()
        tools[READ_LIST]({})

        # Act
        tools[SET_LIST]({"brief": "Protein chemists.", "people": rows(2)})

        # Assert
        self.assertIsNotNone(self.unread())

    def test_later_turns_need_no_read_once_the_list_was_revised(self):
        # Arrange
        self.lists.replace_filters(self.conversation, GERMANY)
        tools = self.tools()
        tools[READ_LIST]({})
        tools[SET_LIST]({"brief": "Protein chemists.", "people": rows(1)})

        # Act
        result = self.tools()[SET_LIST](
            {"brief": "Protein chemists.", "people": rows(1, 3)}
        )

        # Assert
        self.assertTrue(result["changed"])

    def test_changes_the_agent_makes_or_the_server_enforces_do_not_count(self):
        changes = {
            "set_filters": lambda: self.lists.apply_brief_filters(
                self.conversation, {"countries": ("DE",)}
            ),
            "same filters again": lambda: self.lists.replace_filters(
                self.conversation, self.lists.filters(self.conversation)
            ),
            "removal by hand": lambda: self.lists.remove_person(
                self.conversation, "A1"
            ),
            "email lookup": lambda: self.lists.begin_email_lookups(
                self.conversation, ["A3"]
            ),
        }
        self.lists.set_list(self.conversation, rows(1, 2, 3))
        for name, change in changes.items():
            with self.subTest(change=name):
                # Act
                change()

                # Assert
                self.assertIsNone(self.unread())
                result = self.tools()[SET_LIST](
                    {"brief": "Protein chemists.", "people": rows(3)}
                )
                self.assertNotIn("error", result)


@override_settings(**MODEL_SETTINGS)
class TurnNoticeTests(UnreadChangeTestCase):
    def setUp(self):
        super().setUp()
        self.service = RecruitingChatService()

    def apply_without_budget(self, filters):
        with patch(ADMISSION, side_effect=UsageLimitExceededError(Mock())):
            result = self.service.update_filters(self.conversation, filters.as_dict())
        self.assertEqual(result["refill"], "skipped_budget")

    def apply(self, filters):
        with patch(DELAY), self.captureOnCommitCallbacks(execute=True):
            self.service.update_filters(self.conversation, filters.as_dict())
        return self.conversation.executions.latest("id")

    def send(self, text):
        with patch(DELAY), self.captureOnCommitCallbacks(execute=True):
            return self.service.submit_message(self.conversation, text)

    def run_turn(self, execution, *turns):
        """Run the turn; the text of the prompt the model got."""
        provider = FakeProvider([*turns, text_turn("Done.")])
        service = RecruitingChatService(
            provider=provider,
            oa_client=FakeOpenAlex(),
            web_search_client=Mock(configured=False),
            screening_service=Mock(rejects=Mock(return_value=False)),
        )
        service.run_turn(execution.id)
        execution.refresh_from_db()
        self.assertEqual(execution.status, "SUCCEEDED")
        return provider.calls[0][-1].content[0].text

    def test_the_agent_hears_of_a_change_applied_without_budget(self):
        # Arrange
        self.apply_without_budget(GERMANY)

        # Act
        prompt = self.run_turn(self.send("Any protein chemists?"))

        # Assert
        self.assertTrue(prompt.startswith(NOTE))
        self.assertIn("Filters now in force: Germany.", prompt)
        self.assertTrue(prompt.endswith("\n\nAny protein chemists?"))

    def test_only_the_filters_now_in_force_are_told(self):
        # Arrange
        self.apply_without_budget(GERMANY)
        self.apply_without_budget(FRANCE)

        # Act
        prompt = self.run_turn(self.send("Go on."))

        # Assert
        self.assertIn("Filters now in force: France.", prompt)
        self.assertNotIn("Germany", prompt)

    def test_the_notice_stays_out_of_the_chat_and_the_screen(self):
        # Arrange
        self.apply_without_budget(GERMANY)
        execution = self.send("Go on.")
        screening = Mock(rejects=Mock(return_value=False))
        provider = FakeProvider([text_turn("Done.")])

        # Act
        RecruitingChatService(
            provider=provider,
            oa_client=FakeOpenAlex(),
            web_search_client=Mock(configured=False),
            screening_service=screening,
        ).run_turn(execution.id)

        # Assert
        self.assertEqual(screening.rejects.call_args.args[0].content, "Go on.")
        self.assertFalse(
            AgentConversationMessage.objects.filter(
                conversation=self.conversation, content__contains="Server note"
            ).exists()
        )

    def test_the_line_that_starts_a_refill_turn_is_its_own_notice(self):
        # Act
        prompt = self.run_turn(self.apply(GERMANY))

        # Assert
        self.assertEqual(prompt, "Filters changed: Germany")

    def test_the_notice_repeats_until_the_list_is_revised(self):
        # Arrange: the refill turn ended without revising the list.
        self.run_turn(self.apply(GERMANY))

        # Act
        second = self.run_turn(
            self.send("Anyone else?"),
            tool_turn("c1", READ_LIST, {}),
            tool_turn(
                "c2", SET_LIST, {"brief": "Protein chemists.", "people": rows(1, 3)}
            ),
        )
        third = self.run_turn(self.send("Thanks."))

        # Assert
        self.assertTrue(second.startswith(NOTE))
        self.assertEqual(third, "Thanks.")
        self.assertCountEqual(listed(self.conversation), ["A1", "A3"])

    def test_an_unchanged_search_gets_no_notice(self):
        # Act
        prompt = self.run_turn(self.send("Any protein chemists?"))

        # Assert
        self.assertEqual(prompt, "Any protein chemists?")
