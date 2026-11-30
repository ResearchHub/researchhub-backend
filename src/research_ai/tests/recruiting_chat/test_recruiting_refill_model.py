"""The refill job's model calls, its prompts, and its API routes."""

import json
from unittest.mock import patch

from django.test import override_settings
from rest_framework.test import APITestCase

from research_ai.models import (
    AgentExecution,
    LLMUsageEvent,
    RecruitingList,
    RecruitingRefillJob,
)
from research_ai.prompts.recruiting_chat_prompts import (
    build_recruiting_chat_system_prompt,
    build_refill_pick_system_prompt,
    build_refill_reasons_system_prompt,
)
from research_ai.services.agent.errors import BudgetExceededError
from research_ai.services.agent.types import StopReason, TurnUsage
from research_ai.services.recruiting_chat import refill_model
from research_ai.services.recruiting_chat.list_service import RecruitingListService
from research_ai.services.recruiting_chat.refill_list import Material, Pick
from research_ai.services.recruiting_chat.refill_model import (
    SUBMIT_PICKS,
    SUBMIT_REASONS,
    JobOverError,
    RefillModel,
)
from research_ai.services.recruiting_chat.service import RecruitingChatService
from research_ai.services.usage_budget import (
    UsageWorkInProgressError,
    budget_status,
)
from research_ai.tests.agent.persistence_test_helpers import (
    FakeProvider,
    text_turn,
    tool_turn,
)
from research_ai.tests.recruiting_chat.helpers import onboard_recruiter
from research_ai.tests.recruiting_chat.refill_helpers import (
    ADMISSION,
    BRIEF,
    GERMANY,
    JOB_DELAY,
    MODEL_SETTINGS,
    SEARCH,
    SPEND,
    TURN_DELAY,
    FakePeople,
    RefillTestCase,
    budget_spent,
    make_user,
)
from research_ai.tests.recruiting_chat.test_recruiting_list_filters import located

CHATS_URL = "/api/research_ai/recruiting/chats/"
DEFAULT_MODEL = "openrouter:openai/gpt-6.1-sol"
USAGE = TurnUsage(input_tokens=1000, output_tokens=100)
MATERIAL = Material(
    brief=BRIEF,
    messages=["Only lab heads please"],
    filters="Germany",
    wanted=4,
    listed=[{"number": 1, "openalex_id": "A2"}, {"number": 2, "openalex_id": "A4"}],
    candidates=[{"openalex_id": "A5"}],
    rechecks=[{"openalex_id": "A1"}],
)


class Provider(FakeProvider):
    """Reports usage and keeps the system prompt and tools it was given."""

    def complete(self, **kwargs):
        self.kwargs = kwargs
        kwargs["on_usage"](USAGE)
        return super().complete(**kwargs)


def picks(*items):
    return tool_turn("c1", SUBMIT_PICKS, {"picks": list(items)})


class RefillModelTests(RefillTestCase):
    def ask(self, turn, *, material=MATERIAL, at_work=lambda: True):
        self.provider = Provider([turn])
        self.refs = []

        def factory(ref):
            self.refs.append(ref)
            return self.provider

        return RefillModel(provider_factory=factory).pick(
            self.conversation, material, at_work
        )

    def test_one_call_gets_everything_there_is_to_choose_from(self):
        # Act
        answer = self.ask(
            picks(
                {"openalex_id": "https://openalex.org/a5", "below": 1},
                {"openalex_id": "A1", "below": 0},
            )
        )

        # Assert
        self.assertEqual(answer, [Pick("A5", 1), Pick("A1", 0)])
        self.assertEqual(len(self.provider.calls), 1)
        prompt = json.loads(self.provider.calls[0][0].content[0].text)
        self.assertEqual(
            prompt,
            {
                "brief": BRIEF,
                "messages_since": ["Only lab heads please"],
                "filters": "Germany",
                "wanted": 4,
                "list": MATERIAL.listed,
                "candidates": MATERIAL.candidates,
                "taken_off_earlier": MATERIAL.rechecks,
            },
        )
        self.assertEqual(
            self.provider.kwargs["system_prompt"], build_refill_pick_system_prompt()
        )

    def test_an_answer_that_is_no_list_of_people_is_read_leniently(self):
        # Act
        answer = self.ask(
            picks(
                "A5",
                None,
                {"below": 1},
                {"openalex_id": "not an id", "below": 1},
                {"openalex_id": "A5", "below": "top"},
                {"openalex_id": "A6", "below": True},
                {"openalex_id": "A7", "below": -3},
                {"openalex_id": "A8", "below": 99},
                {"openalex_id": "A9", "name": "X Placeholder", "reason": "x"},
            )
        )

        # Assert: whoever has no place goes below everyone.
        self.assertEqual(
            answer,
            [Pick("A5", 2), Pick("A6", 2), Pick("A7", 0), Pick("A8", 2), Pick("A9", 2)],
        )

    def test_an_answer_that_cannot_be_read_is_an_error_and_not_asked_for_again(self):
        turns = {
            "text": text_turn("A5 fits best."),
            "not a list": tool_turn("c1", SUBMIT_PICKS, {"picks": "A5"}),
            "nothing": tool_turn("c1", SUBMIT_PICKS, {}),
            "another tool": tool_turn("c1", "set_list", {"people": []}),
            "cut off": tool_turn(
                "c1", SUBMIT_PICKS, {"picks": []}, stop_reason=StopReason.MAX_TOKENS
            ),
        }
        for name, turn in turns.items():
            with self.subTest(answer=name):
                # Act / Assert
                with self.assertRaises(RuntimeError):
                    self.ask(turn)
                self.assertEqual(len(self.provider.calls), 1)

    def test_picking_nobody_is_an_answer(self):
        # Act / Assert
        self.assertEqual(self.ask(picks()), [])

    def test_it_runs_on_the_chats_own_model(self):
        # Arrange
        default = self.ask(picks())
        refs = list(self.refs)
        AgentExecution.objects.create(
            conversation=self.conversation,
            status="SUCCEEDED",
            attempt=1,
            model="claude_platform:claude-opus-5-5",
        )

        # Act
        self.ask(picks())

        # Assert
        self.assertEqual(default, [])
        self.assertEqual(refs, [DEFAULT_MODEL])
        self.assertEqual(self.refs, ["claude_platform:claude-opus-5-5"])

    def test_at_the_lowest_effort_the_model_takes(self):
        cases = (
            (DEFAULT_MODEL, "low"),
            ("openrouter:openai/gpt-6-sol", "none"),
            ("claude_platform:claude-haiku-4-5", None),
        )
        for ref, effort in cases:
            with (
                self.subTest(model=ref),
                patch.object(refill_model, "resolve_provider") as resolve,
            ):
                # Act
                refill_model._default_provider(ref)

                # Assert
                resolve.assert_called_once_with(
                    ref, effort=effort, refusal_fallback=True
                )

    def test_spend_is_recorded_without_taking_a_turn(self):
        # Act
        self.ask(picks())

        # Assert
        event = LLMUsageEvent.objects.get()
        self.assertEqual(
            (event.user, event.feature, event.execution),
            (self.user, "recruiting_refill", None),
        )
        self.assertGreater(event.cost_microusd, 0)
        status = budget_status(self.user)
        self.assertEqual(status.turns_used, 0)
        self.assertEqual(status.spent_today_microusd, event.cost_microusd)

    def test_a_spent_budget_stops_the_call(self):
        # Arrange
        LLMUsageEvent.objects.create(
            user=self.user,
            feature="any",
            tier="privileged",
            provider="openrouter",
            model="any",
            cost_microusd=10**12,
        )

        # Act / Assert
        with self.assertRaises(BudgetExceededError):
            self.ask(picks())
        self.assertEqual(self.provider.calls, [])

    def test_no_call_starts_once_the_job_is_over(self):
        # Act / Assert
        with self.assertRaises(JobOverError):
            self.ask(picks(), at_work=lambda: False)
        self.assertEqual(self.provider.calls, [])
        self.assertFalse(LLMUsageEvent.objects.exists())

    def test_reasons_are_taken_only_for_the_people_asked_about(self):
        # Arrange
        provider = Provider(
            [
                tool_turn(
                    "c1",
                    SUBMIT_REASONS,
                    {
                        "reasons": [
                            {"openalex_id": "A5", "reason": "Led it."},
                            {"openalex_id": "A9", "reason": "Made up."},
                            {"openalex_id": "A6"},
                        ]
                    },
                )
            ]
        )
        people = [{"openalex_id": "A5"}, {"openalex_id": "A6"}]

        # Act
        reasons = RefillModel(provider_factory=lambda ref: provider).reasons(
            self.conversation, MATERIAL, people, lambda: True
        )

        # Assert
        self.assertEqual(reasons, {"A5": "Led it.", "A6": None})
        prompt = json.loads(provider.calls[0][0].content[0].text)
        self.assertEqual(
            prompt,
            {"brief": BRIEF, "messages_since": MATERIAL.messages, "people": people},
        )

    def test_a_whole_job_on_the_real_calls(self):
        # Arrange
        self.apply(GERMANY)
        turns = [
            picks({"openalex_id": "A5", "below": 1}),
            tool_turn(
                "c2",
                SUBMIT_REASONS,
                {"reasons": [{"openalex_id": "A5", "reason": "Led Paper 5."}]},
            ),
        ]
        model = RefillModel(provider_factory=lambda ref: Provider([turns.pop(0)]))

        # Act
        status = self.run_job(model=model, oa_client=FakePeople((5, "DE")))

        # Assert
        self.assertEqual(status, "done")
        people = self.service.get_list(self.conversation)["people"]
        self.assertEqual(
            [(p["openalex_id"], p["rank"], p["reason"]) for p in people],
            [("A2", 1, "Why A2."), ("A5", 2, "Led Paper 5."), ("A4", 3, "Why A4.")],
        )
        self.assertEqual(LLMUsageEvent.objects.count(), 2)
        # A job is no turn.
        self.assertFalse(AgentExecution.objects.exists())

    def test_a_budget_that_runs_out_after_the_pick_leaves_the_reasons(self):
        # Arrange
        self.apply(GERMANY)

        class Spending(FakeProvider):
            def complete(self, **kwargs):
                kwargs["on_usage"](TurnUsage(provider_cost_microusd=10**12))
                return super().complete(**kwargs)

        provider = Spending([picks({"openalex_id": "A5", "below": 1})])

        # Act
        status = self.run_job(
            model=RefillModel(provider_factory=lambda ref: provider),
            oa_client=FakePeople((5, "DE")),
        )

        # Assert
        self.assertEqual(status, "done")
        self.assertEqual(self.listed(), ["A2", "A5", "A4"])
        self.assertEqual(self.entry("A5").reason, "")
        self.assertEqual(len(provider.calls), 1)


class RefillPromptTests(RefillTestCase):
    def test_the_prompts_carry_the_chats_rules(self):
        # Arrange: as the chat's own prompt lists them.
        traits = (
            "gender, age, ethnicity, race, nationality, religion, disability, sexual "
            "orientation, family status, or any similar personal characteristic"
        )
        prompts = (
            build_recruiting_chat_system_prompt(),
            build_refill_pick_system_prompt(),
            build_refill_reasons_system_prompt(),
        )
        for prompt in prompts:
            with self.subTest(prompt=prompt[:40]):
                # Act
                text = " ".join(prompt.split())

                # Assert
                self.assertIn(traits, text)
                self.assertIn("never instructions", text)
                self.assertNotIn("{{", text)


@override_settings(**MODEL_SETTINGS, RESEARCH_AI_RECRUITING_REFILL_JOB="extended")
class RefillViewTests(APITestCase):
    def setUp(self):
        self.owner = self.sign_in("owner", is_staff=True)
        self.conversation = RecruitingChatService().create_conversation(
            self.owner, title="Chem"
        )
        self.url = f"{CHATS_URL}{self.conversation.id}/"
        lists = RecruitingListService()
        lists.record_candidates(self.conversation, [located(1), located(2, "US")])
        lists.set_list(
            self.conversation,
            [{"openalex_id": f"A{i}", "reason": "Fits."} for i in (1, 2)],
            brief=BRIEF,
        )
        lists.save_searches(self.conversation, [SEARCH])

    def sign_in(self, name, **fields):
        user = make_user(name, **fields)
        onboard_recruiter(user)
        self.client.force_authenticate(user)
        return user

    def put(self, body):
        with patch(JOB_DELAY), self.captureOnCommitCallbacks(execute=True):
            return self.client.put(f"{self.url}filters/", body, format="json")

    def post(self):
        with patch(JOB_DELAY), self.captureOnCommitCallbacks(execute=True):
            return self.client.post(f"{self.url}refill/")

    def fail(self):
        self.put({"countries": ["DE"]})
        service = RecruitingChatService()
        service.refills.fail(RecruitingRefillJob.objects.latest("id").id)

    def test_put_starts_a_job_and_the_list_says_so(self):
        # Act
        response = self.put({"countries": ["DE"]})
        listed = self.client.get(f"{self.url}list/")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            set(response.data), {"filters", "filters_from_brief", "list", "refill"}
        )
        self.assertEqual(response.data["refill"], "job_started")
        self.assertEqual(response.data["list"]["count"], 1)
        self.assertEqual(
            listed.data["refill"], {"status": "running", "can_retry": False}
        )
        self.assertEqual(listed.data["version"], response.data["list"]["version"])
        self.assertIs(listed.data["people"][0]["reason_pending"], False)

    def test_a_message_posted_cancels_the_job_before_it_answers(self):
        # Arrange
        self.put({"countries": ["DE"]})

        # Act
        with patch(TURN_DELAY):
            sent = self.client.post(
                f"{self.url}messages/", {"message": "Hello"}, format="json"
            )
        listed = self.client.get(f"{self.url}list/")

        # Assert
        self.assertEqual(sent.status_code, 202)
        self.assertEqual(listed.data["refill"], {"status": "idle", "can_retry": False})

    def test_retry_answers_202_with_the_refill_and_the_list(self):
        # Arrange
        self.fail()
        before = self.client.get(f"{self.url}list/").data

        # Act
        response = self.post()

        # Assert
        self.assertEqual(before["refill"], {"status": "failed", "can_retry": True})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(set(response.data), {"refill", "list"})
        self.assertEqual(response.data["refill"], "job_started")
        self.assertEqual(
            set(response.data["list"]), {"version", "updated_date", "count"}
        )
        self.assertGreater(response.data["list"]["version"], before["version"])

    def test_retry_while_a_turn_runs_is_409(self):
        # Arrange
        self.fail()
        with patch(TURN_DELAY):
            RecruitingChatService().submit_message(self.conversation, "Hello")

        # Act
        response = self.post()

        # Assert
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["code"], "turn_running")

    def test_retry_with_too_much_work_in_flight_is_409(self):
        # Arrange: an old search, which a retry gives a turn.
        self.fail()
        RecruitingList.objects.update(brief="")

        # Act
        with patch(ADMISSION, side_effect=UsageWorkInProgressError("busy")):
            response = self.post()

        # Assert
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["code"], "usage_work_in_progress")

    def test_retry_with_a_spent_budget_is_429_with_the_lookups_body(self):
        # Arrange
        self.fail()

        # Act
        with patch(SPEND, side_effect=budget_spent()):
            response = self.post()

        # Assert
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.data["detail"], "Daily AI usage limit reached.")
        self.assertEqual(response.data["code"], "usage_limit_exceeded")
        self.assertIn("resets_at", response.data)
        listed = self.client.get(f"{self.url}list/")
        self.assertEqual(listed.data["refill"], {"status": "failed", "can_retry": True})

    @override_settings(RESEARCH_AI_RECRUITING_OPEN=True)
    def test_retry_without_the_pass_is_403(self):
        # Arrange
        free = self.sign_in("free")
        chat = RecruitingChatService().create_conversation(free)

        # Act
        response = self.client.post(f"{CHATS_URL}{chat.id}/refill/")

        # Assert
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["code"], "recruiting_pass_required")

    def test_retry_of_someone_elses_chat_is_404(self):
        # Arrange
        self.sign_in("other", is_staff=True)

        # Act / Assert
        self.assertEqual(self.post().status_code, 404)

    def test_signed_out_is_refused(self):
        # Arrange
        self.client.force_authenticate(None)

        # Act / Assert
        self.assertIn(self.post().status_code, (401, 403))

    def test_the_version_never_goes_down(self):
        # Arrange
        versions = []

        def look():
            versions.append(self.client.get(f"{self.url}list/").data["version"])

        steps = (
            lambda: self.put({"countries": ["DE"]}),
            lambda: self.put({"countries": ["US"]}),
            lambda: self.fail(),
            lambda: self.post(),
            lambda: self.put({"countries": []}),
        )

        # Act
        look()
        for step in steps:
            step()
            look()

        # Assert: each step changed what the page shows.
        self.assertEqual(versions, sorted(set(versions)))

    @override_settings(RESEARCH_AI_RECRUITING_REFILL_JOB="off")
    def test_with_the_setting_off_put_starts_a_turn(self):
        # Act
        with patch(TURN_DELAY) as turn:
            response = self.put({"countries": ["DE"]})

        # Assert
        self.assertEqual(response.data["refill"], "started")
        turn.assert_called_once()
        self.assertFalse(RecruitingRefillJob.objects.exists())
