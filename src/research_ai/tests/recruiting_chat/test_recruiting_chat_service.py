from unittest.mock import ANY, Mock, patch

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase, override_settings

from note.tests.helpers import create_note
from research_ai.models import (
    AgentExecution,
    AgentMessageScreening,
    RecruitingCandidate,
    RecruitingListEntry,
)
from research_ai.prompts.assistant_chat_prompts import (
    build_assistant_chat_system_prompt,
    build_profile_notice,
)
from research_ai.prompts.notebook_chat_prompts import build_notebook_chat_system_prompt
from research_ai.prompts.recruiting_chat_prompts import (
    build_recruiting_chat_system_prompt,
)
from research_ai.services.agent.types import TurnUsage
from research_ai.services.assistant_chat import AssistantChatService
from research_ai.services.jev_client import MODEL, Decision, DecisionError
from research_ai.services.message_screening.service import QUESTIONS
from research_ai.services.notebook_chat import NotebookChatService
from research_ai.services.recruiting_chat.contact_tools import FIND_EMAILS
from research_ai.services.recruiting_chat.filter_tools import SET_FILTERS
from research_ai.services.recruiting_chat.list_tools import READ_LIST, SET_LIST
from research_ai.services.recruiting_chat.service import (
    WORKFLOW,
    RecruitingChatService,
)
from research_ai.services.recruiting_chat.workflow import SCREENING_QUESTIONS
from research_ai.tests.agent.persistence_test_helpers import (
    FakeProvider,
    text_turn,
    tool_turn,
)
from research_ai.tests.notebook_chat.test_people_search_tools import (
    FakeOpenAlex,
    _authorship,
    _work,
)
from researchhub_access_group.constants import ADMIN
from researchhub_access_group.models import Permission
from researchhub_document.models import ResearchhubUnifiedDocument

MODEL_SETTINGS = {
    "ANTHROPIC_AWS_WORKSPACE_ID": "ws-test",
    "AWS_REGION_NAME": "us-east-1",
    "OPENROUTER_API_KEY": "or-test",
}
# For an extended account (the test user is staff).
RECRUITING_TOOLS = [
    "find_people",
    SET_LIST,
    READ_LIST,
    SET_FILTERS,
    FIND_EMAILS,
    "search_institutions",
    "search_authors",
    "get_author",
    "get_author_works",
    "get_work_abstract",
    "search_work_fulltext",
    "search_works",
    "read_attachment",
    "search_attachment",
    "view_attachment_pages",
    "web_fetch",
]
JEV_FROM_SETTINGS = (
    "research_ai.services.message_screening.service.JevClient.from_settings"
)


def _openalex():
    """Two people, each leading one paper on the topic."""
    return FakeOpenAlex(
        semantic=[
            _work(
                "W1",
                "Spike sorting at scale",
                [_authorship("A1", "Ash Placeholder", "first")],
                doi="https://doi.org/10.1/w1",
            ),
            _work(
                "W2",
                "Dense electrode arrays",
                [_authorship("A2", "Bea Placeholder", "first")],
            ),
        ]
    )


def _jev(**answers):
    client = Mock(model=MODEL)
    client.decide.return_value = Decision(model=MODEL, answers=answers, cost_microusd=5)
    return client


class UsageReportingProvider(FakeProvider):
    def complete(self, **kwargs):
        turn = super().complete(**kwargs)
        if turn.usage is not None:
            kwargs["on_usage"](turn.usage)
        return turn


@override_settings(**MODEL_SETTINGS)
class RecruitingChatServiceTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="recruiter@researchhub_test.com",
            password="password",
            email="recruiter@researchhub_test.com",
            is_staff=True,
        )
        self.service = self._service()
        self.conversation = self.service.create_conversation(self.user)

    @staticmethod
    def _service(provider=None, oa_client=None, **kwargs):
        return RecruitingChatService(
            provider=provider,
            oa_client=_openalex() if oa_client is None else oa_client,
            web_search_client=Mock(configured=False),
            **kwargs,
        )

    def _submit(self, text="Hiring an electrophysiologist for spike sorting."):
        with (
            patch("research_ai.tasks.run_notebook_chat_turn_task.delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            execution = self.service.submit_message(self.conversation, text)
        return execution, delay

    def _run(self, execution, turns, **kwargs):
        provider = FakeProvider(turns)
        with patch.object(provider, "complete", wraps=provider.complete) as complete:
            result = self._service(provider=provider, **kwargs).run_turn(execution.id)
        execution.refresh_from_db()
        return result, complete

    def _finish(self, execution):
        execution.status = AgentExecution.Status.SUCCEEDED
        execution.save(update_fields=["status"])

    # -- turn setup ----------------------------------------------------------

    def test_submit_message_records_the_recruiting_prompt(self):
        # Act
        execution, delay = self._submit()

        # Assert
        self.assertEqual(execution.conversation.workflow, WORKFLOW)
        self.assertEqual(execution.system_prompt, build_recruiting_chat_system_prompt())
        self.assertIn("never in the chat", execution.system_prompt)
        self.assertIn("last known", execution.system_prompt)
        self.assertNotIn("note_id", execution.configuration)
        self.conversation.refresh_from_db()
        self.assertEqual(
            self.conversation.title, "Hiring an electrophysiologist for spike sorting."
        )
        delay.assert_called_once_with(execution.id)

    def test_a_recruiting_turn_gets_exactly_its_tools_and_no_web_search(self):
        # Arrange
        execution, _delay = self._submit()
        provider = FakeProvider([text_turn("Done.")])

        # Act
        with (
            patch(
                "research_ai.services.notebook_chat.service.resolve_provider",
                return_value=provider,
            ) as resolver,
            patch.object(provider, "complete", wraps=provider.complete) as complete,
        ):
            self._service().run_turn(execution.id)

        # Assert
        self.assertEqual(complete.call_args.kwargs["rendered_tools"], RECRUITING_TOOLS)
        resolver.assert_called_once_with(
            ANY,
            native_tools=frozenset(),
            image_loader=ANY,
            refusal_fallback=True,
            effort=ANY,
        )

    def test_the_bare_engine_the_worker_task_builds_runs_a_recruiting_turn(self):
        # Arrange: the Celery task constructs NotebookChatService() with no
        # workflow; the turn's setup must come from the conversation.
        execution, _delay = self._submit()
        provider = FakeProvider([text_turn("Done.")])
        engine = NotebookChatService(
            provider=provider,
            oa_client=_openalex(),
            web_search_client=Mock(configured=False),
        )

        # Act
        with patch.object(provider, "complete", wraps=provider.complete) as complete:
            result = engine.run_turn(execution.id)

        # Assert
        self.assertEqual(result["final_text"], "Done.")
        self.assertEqual(complete.call_args.kwargs["rendered_tools"], RECRUITING_TOOLS)

    def test_notebook_and_assistant_turns_are_unchanged(self):
        # Arrange
        note, _content = create_note(self.user, organization=None)
        notebook = NotebookChatService(
            oa_client=Mock(), web_search_client=Mock(configured=False)
        )
        notebook_chat = notebook.create_conversation(note, self.user)
        assistant = AssistantChatService(
            oa_client=Mock(), web_search_client=Mock(configured=False)
        )
        assistant_chat = assistant.create_conversation(self.user)
        self._grant_note_admin(note)

        for service, conversation, prompt, args in (
            (
                notebook,
                notebook_chat,
                build_notebook_chat_system_prompt(note) + build_profile_notice(None),
                (note, notebook_chat, "Summarise this."),
            ),
            (
                assistant,
                assistant_chat,
                build_assistant_chat_system_prompt() + build_profile_notice(None),
                (assistant_chat, "Find grants."),
            ),
        ):
            with self.subTest(workflow=conversation.workflow):
                with (
                    patch("research_ai.tasks.run_notebook_chat_turn_task.delay"),
                    self.captureOnCommitCallbacks(execute=True),
                ):
                    execution = service.submit_message(*args)
                provider = FakeProvider([text_turn("Done.")])

                # Act
                with patch.object(
                    provider, "complete", wraps=provider.complete
                ) as complete:
                    NotebookChatService(
                        provider=provider,
                        oa_client=Mock(),
                        web_search_client=Mock(configured=False),
                    ).run_turn(execution.id)

                # Assert
                self.assertEqual(execution.system_prompt, prompt)
                tools = complete.call_args.kwargs["rendered_tools"]
                self.assertNotIn(SET_LIST, tools)
                self.assertNotIn(READ_LIST, tools)
                self.assertIn("web_search", tools)
                self.assertIn("get_user_profile", tools)
                # The staff-only people search stays in the assistant.
                self.assertIn("find_people", tools)

    def _grant_note_admin(self, note):
        Permission.objects.create(
            access_type=ADMIN,
            content_type=ContentType.objects.get_for_model(ResearchhubUnifiedDocument),
            object_id=note.unified_document.id,
            user=self.user,
        )

    # -- the list across turns ----------------------------------------------

    def test_only_people_find_people_returned_can_be_listed_across_turns(self):
        # Arrange / Act: turn 1 searches and lists A1.
        first, _delay = self._submit()
        self._run(
            first,
            [
                tool_turn("t1", "find_people", {"description": "spike sorting"}),
                tool_turn(
                    "t2",
                    SET_LIST,
                    {
                        "brief": "Spike sorting.",
                        "people": [{"openalex_id": "A1", "reason": "Leads it."}],
                    },
                ),
                text_turn("Searched spike sorting; listed one person."),
            ],
        )
        self._finish(first)

        # Act: turn 2 adds A2 (found in turn 1) and A9 (never found).
        second, _delay = self._submit("Add more people.")
        self._run(
            second,
            [
                tool_turn(
                    "t3",
                    SET_LIST,
                    {
                        "brief": "Spike sorting.",
                        "people": [
                            {"openalex_id": "A1"},
                            {"openalex_id": "A2", "reason": "Arrays."},
                            {"openalex_id": "A9", "reason": "Made up."},
                        ],
                    },
                ),
                text_turn("Added one."),
            ],
        )

        # Assert
        self.assertEqual(second.status, AgentExecution.Status.SUCCEEDED)
        self.assertEqual(
            list(
                RecruitingListEntry.objects.order_by("rank").values_list(
                    "openalex_id", "name", "reason"
                )
            ),
            [
                ("A1", "Ash Placeholder", "Leads it."),
                ("A2", "Bea Placeholder", "Arrays."),
            ],
        )
        self.assertEqual(
            set(RecruitingCandidate.objects.values_list("openalex_id", flat=True)),
            {"A1", "A2"},
        )
        data = self.service.representation(self.conversation)
        self.assertEqual(data["list"]["version"], 2)
        self.assertEqual(data["list"]["count"], 2)
        set_list_calls = [
            item
            for execution in data["executions"]
            for item in execution["activity"]
            if item.get("tool") == SET_LIST
        ]
        self.assertEqual([item["list_version"] for item in set_list_calls], [1, 2])
        self.assertEqual(set_list_calls[0]["label"], "Updated the list")

    def test_set_filters_in_a_turn_applies_to_the_next_search_and_shows(self):
        # Arrange: A1 works in Germany, A2 in the US.
        def record(index, country):
            return {
                "id": f"https://openalex.org/A{index}",
                "display_name": f"Person{index} Placeholder",
                "last_known_institutions": [
                    {
                        "id": f"https://openalex.org/I{index}",
                        "country_code": country,
                        "type": "education",
                        "lineage": [f"https://openalex.org/I{index}"],
                    }
                ],
                "counts_by_year": [{"year": 2020, "works_count": 1}],
            }

        client = _openalex()
        client.authors = {"A1": record(1, "DE"), "A2": record(2, "US")}
        execution, _delay = self._submit("Spike sorting, must be based in the EU.")

        # Act
        self._run(
            execution,
            [
                tool_turn("t1", SET_FILTERS, {"countries": ["EU"]}),
                tool_turn("t2", "find_people", {"description": "spike sorting"}),
                text_turn("Set the EU filter and searched."),
            ],
            oa_client=client,
        )

        # Assert: the search ran under the saved filter and kept only A1.
        lookup = client.calls_to("authors")[-1]
        self.assertIn("last_known_institutions.country_code:AT|BE|", lookup["filter"])
        self.assertIn("counts_by_year", lookup["select"])
        self.assertIn("affiliations", lookup["select"])
        self.assertEqual(
            list(RecruitingCandidate.objects.values_list("openalex_id", flat=True)),
            ["A1"],
        )
        data = self.service.representation(self.conversation)
        item = next(
            item
            for item in data["executions"][0]["activity"]
            if item.get("tool") == SET_FILTERS
        )
        self.assertEqual(item["label"], "Set filters")
        self.assertTrue(item["detail"].startswith("Austria, Belgium, Bulgaria"))
        self.assertEqual(item["list_version"], 1)
        self.assertEqual(
            self.service.get_list(self.conversation)["filters_from_brief"],
            ["countries"],
        )

    def test_recruiting_searches_never_report_pool_sizes(self):
        # Arrange
        from research_ai.services.notebook_chat.people_search_tools import (
            PeopleSearchToolset,
        )
        from research_ai.services.notebook_chat.workflows import WorkflowTurn
        from research_ai.services.recruiting_chat.workflow import RecruitingWorkflow

        built = []

        def factory(**kwargs):
            built.append(PeopleSearchToolset(**kwargs))
            return built[-1]

        empty = Mock(build_tools=Mock(return_value=[]))
        turn = WorkflowTurn(
            conversation=self.conversation,
            oa_client=_openalex(),
            attachment_toolset=empty,
            web_fetch_toolset=empty,
            native_tool_names=frozenset(),
        )
        RecruitingWorkflow(people_search_toolset_factory=factory).build_toolset(turn)

        # Act
        result = built[0].find_people({"description": "spike sorting"})

        # Assert
        self.assertEqual(len(result["people"]), 2)
        self.assertNotIn("works_matched", result)
        self.assertNotIn("people_found", result)
        self.assertFalse(
            any(char.isdigit() for note in result.get("notes", []) for char in note)
        )

    def test_find_emails_in_a_turn_stores_results_on_the_list(self):
        # Arrange: turn 1 lists A1; turn 2 looks up their email.
        from research_ai.services.recruiting_chat.contact_lookup import (
            ContactResult,
        )
        from research_ai.services.recruiting_chat.contact_service import (
            RecruitingContactService,
        )

        first, _delay = self._submit()
        self._run(
            first,
            [
                tool_turn("t1", "find_people", {"description": "spike sorting"}),
                tool_turn(
                    "t2",
                    SET_LIST,
                    {
                        "brief": "Spike sorting.",
                        "people": [{"openalex_id": "A1", "reason": "Leads it."}],
                    },
                ),
                text_turn("Listed one person."),
            ],
        )
        self._finish(first)
        lookup = Mock()
        lookup.find.return_value = ContactResult(
            "found", "ash@uni.example.edu", "https://uni.example.edu/ash"
        )
        contacts = RecruitingContactService(lookup=lookup, events=Mock())
        second, _delay = self._submit("Find their emails.")

        # Act
        _result, complete = self._run(
            second,
            [
                tool_turn("t3", FIND_EMAILS, {"openalex_ids": ["A1"]}),
                text_turn("Found 1 address from public web pages."),
            ],
            contact_service=contacts,
        )

        # Assert
        self.assertEqual(second.status, AgentExecution.Status.SUCCEEDED)
        entry = RecruitingListEntry.objects.get(openalex_id="A1")
        self.assertEqual(
            (entry.email_status, entry.email, entry.email_source_url),
            ("found", "ash@uni.example.edu", "https://uni.example.edu/ash"),
        )
        tool_result = next(
            block
            for message in complete.call_args_list[-1].kwargs["messages"]
            for block in message.content
            if getattr(block, "tool_use_id", None) == "t3"
        )
        self.assertEqual(tool_result.content["found"], 1)
        self.assertNotIn("ash@uni.example.edu", str(tool_result.content))

    def test_the_prompt_explains_email_lookup_for_both_kinds_of_account(self):
        # Act
        prompt = build_recruiting_chat_system_prompt()

        # Assert
        self.assertIn("find_emails", prompt)
        self.assertIn("comes with the Scientist Finder pass", prompt)
        self.assertIn("25 people per call", prompt)
        self.assertNotIn("not available yet", prompt)

    def test_run_turn_accounts_usage_to_the_recruiting_feature(self):
        # Arrange
        with (
            patch("research_ai.tasks.run_notebook_chat_turn_task.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            execution = self.service.submit_message(
                self.conversation,
                "Hiring a chemist.",
                model_ref="claude_platform:claude-opus-5-5",
            )
        provider = UsageReportingProvider(
            [text_turn("Done.", usage=TurnUsage(input_tokens=1000, output_tokens=100))]
        )

        # Act
        self._service(provider=provider).run_turn(execution.id)

        # Assert
        event = execution.usage_events.get()
        self.assertEqual(event.feature, WORKFLOW)
        self.assertEqual(event.user, self.user)
        self.assertGreater(event.cost_microusd, 0)

    # -- screening -------------------------------------------------------------

    def test_the_recruiting_screen_asks_its_own_question_and_rejects_at_threshold(
        self,
    ):
        cases = ((0.95, True), (0.5, False))
        for score, rejected in cases:
            with self.subTest(score=score):
                # Arrange
                execution, _delay = self._submit(f"Message scored {score}")
                client = _jev(off_purpose=score)

                # Act
                with patch(JEV_FROM_SETTINGS, return_value=client):
                    self._run(execution, [text_turn("Done.")])

                # Assert
                _state, questions = client.decide.call_args.args
                self.assertEqual(questions, SCREENING_QUESTIONS)
                self.assertEqual(list(questions), ["off_purpose"])
                screening = AgentMessageScreening.objects.get(
                    message=execution.trigger_message
                )
                self.assertIsNone(screening.promotional)
                self.assertEqual(screening.off_purpose, score)
                self.assertEqual(screening.flagged, rejected)
                self.assertEqual(
                    execution.status,
                    AgentExecution.Status.FAILED
                    if rejected
                    else AgentExecution.Status.SUCCEEDED,
                )
                self._finish(execution)

    def test_a_screen_outage_lets_a_recruiting_message_through(self):
        # Arrange
        execution, _delay = self._submit()
        client = Mock(model=MODEL)
        client.decide.side_effect = DecisionError("Jev returned no decision: 503")

        # Act
        with patch(JEV_FROM_SETTINGS, return_value=client):
            self._run(execution, [text_turn("Done.")])

        # Assert
        self.assertEqual(execution.status, AgentExecution.Status.SUCCEEDED)

    def test_the_assistant_screen_keeps_its_two_questions(self):
        # Arrange
        assistant = AssistantChatService(
            oa_client=Mock(), web_search_client=Mock(configured=False)
        )
        chat = assistant.create_conversation(self.user)
        with (
            patch("research_ai.tasks.run_notebook_chat_turn_task.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            execution = assistant.submit_message(chat, "Find grants.")
        client = _jev(promotional=0.1, off_purpose=0.1)

        # Act
        with patch(JEV_FROM_SETTINGS, return_value=client):
            NotebookChatService(
                provider=FakeProvider([text_turn("Done.")]),
                oa_client=Mock(),
                web_search_client=Mock(configured=False),
            ).run_turn(execution.id)

        # Assert
        _state, questions = client.decide.call_args.args
        self.assertEqual(questions, QUESTIONS)

    # -- chats ---------------------------------------------------------------

    def test_get_conversation_is_scoped_to_owner_and_workflow(self):
        # Arrange
        other = get_user_model().objects.create_user(
            username="other@researchhub_test.com",
            email="other@researchhub_test.com",
        )
        assistant_chat = AssistantChatService().create_conversation(self.user)

        # Act / Assert
        self.assertEqual(
            self.service.get_conversation(self.user, self.conversation.id),
            self.conversation,
        )
        self.assertIsNone(self.service.get_conversation(other, self.conversation.id))
        self.assertIsNone(self.service.get_conversation(self.user, assistant_chat.id))
        self.assertIsNone(
            AssistantChatService().get_conversation(self.user, self.conversation.id)
        )

    def test_removing_a_person_publishes_a_list_event(self):
        # Arrange
        self.service.lists.record_candidates(
            self.conversation,
            [{"openalex_id": "A1", "name": "Ash Placeholder", "matched_works": []}],
        )
        self.service.lists.set_list(
            self.conversation, [{"openalex_id": "A1", "reason": "Fits."}]
        )
        events = Mock()
        self.service.engine.events = events

        # Act
        summary = self.service.remove_person(self.conversation, "A1")

        # Assert
        self.assertEqual(summary["count"], 0)
        events.publish.assert_called_once_with(
            self.conversation.id, None, "list_updated"
        )
