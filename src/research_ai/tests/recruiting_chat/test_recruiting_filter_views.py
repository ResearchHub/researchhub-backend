from unittest.mock import Mock, patch

import requests
from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase

from research_ai.models import (
    AgentConversation,
    AgentConversationMessage,
    AgentExecution,
    RecruitingListEntry,
)
from research_ai.services.recruiting_chat.list_service import RecruitingListService
from research_ai.services.usage_budget import (
    UsageLimitExceededError,
    UsageWorkInProgressError,
)
from research_ai.tests.recruiting_chat.helpers import onboard_recruiter
from research_ai.tests.recruiting_chat.test_recruiting_chat_views import (
    CHATS_URL,
    MODEL_SETTINGS,
)
from research_ai.tests.recruiting_chat.test_recruiting_list_filters import located

INSTITUTIONS_URL = "/api/research_ai/recruiting/institutions/"
ADMISSION = "research_ai.services.notebook_chat.service.atomic_turn_admission"
DELAY = "research_ai.tasks.run_notebook_chat_turn_task.delay"
GERMANY_INDUSTRY = {"countries": ["DE", "FR"], "sectors": ["industry"]}


@override_settings(**MODEL_SETTINGS)
class RecruitingFiltersViewTests(APITestCase):
    def setUp(self):
        user_model = get_user_model()
        # Staff, so extended.
        self.owner = user_model.objects.create_user(
            username="owner@researchhub_test.com",
            email="owner@researchhub_test.com",
            is_staff=True,
        )
        onboard_recruiter(self.owner)
        self.client.force_authenticate(self.owner)
        self.chat_id = self.client.post(CHATS_URL, {}, format="json").data[
            "conversation_id"
        ]
        self.conversation = AgentConversation.objects.get(id=self.chat_id)
        self.conversation.title = "Protein chemists"
        self.conversation.save(update_fields=["title"])

    def _url(self, suffix):
        return f"{CHATS_URL}{self.chat_id}/{suffix}"

    def _put(self, body):
        with patch(DELAY) as delay, self.captureOnCommitCallbacks(execute=True):
            response = self.client.put(self._url("filters/"), body, format="json")
        return response, delay

    def _with_list(self, *people):
        lists = RecruitingListService()
        lists.record_candidates(self.conversation, list(people))
        lists.set_list(
            self.conversation,
            [{"openalex_id": p["openalex_id"], "reason": "Fits."} for p in people],
        )

    def test_put_prunes_writes_the_line_and_starts_a_refill_turn(self):
        # Arrange
        self._with_list(located(1), located(2, "US", kind="company"), located(3, "FR"))
        self.conversation.recruiting_list.refresh_from_db()
        version = self.conversation.recruiting_list.version

        # Act
        response, delay = self._put(
            {"countries": ["DE", "FR"], "sectors": ["academia"]}
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["refill"], "started")
        self.assertEqual(response.data["filters_from_brief"], [])
        self.assertEqual(response.data["filters"]["countries"], ["DE", "FR"])
        self.assertEqual(response.data["list"]["count"], 2)
        self.assertEqual(response.data["list"]["version"], version + 1)
        self.assertEqual(
            list(RecruitingListEntry.objects.values_list("openalex_id", flat=True)),
            ["A1", "A3"],
        )
        message = AgentConversationMessage.objects.get(conversation=self.conversation)
        self.assertEqual(message.role, AgentConversationMessage.Role.USER)
        self.assertEqual(
            message.content, "Filters changed: Germany, France; academia only"
        )
        execution = AgentExecution.objects.get(conversation=self.conversation)
        self.assertEqual(execution.trigger_message_id, message.id)
        self.assertEqual(execution.status, AgentExecution.Status.PENDING)
        delay.assert_called_once_with(execution.id)
        # The chat shows it as an ordinary running turn.
        chat = self.client.get(self._url(""))
        self.assertEqual(chat.data["executions"][0]["status"], "PENDING")
        self.assertEqual(chat.data["messages"][0]["content"], message.content)

    def test_put_without_budget_prunes_and_writes_the_line_but_skips_the_turn(self):
        # Arrange
        self._with_list(located(1), located(2, "US"))

        # Act
        with patch(ADMISSION, side_effect=UsageLimitExceededError(Mock())):
            response, delay = self._put({"countries": ["DE"]})

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["refill"], "skipped_budget")
        self.assertEqual(response.data["list"]["count"], 1)
        delay.assert_not_called()
        self.assertFalse(AgentExecution.objects.filter(conversation=self.conversation))
        self.assertEqual(
            list(
                AgentConversationMessage.objects.filter(
                    conversation=self.conversation
                ).values_list("content", flat=True)
            ),
            ["Filters changed: Germany"],
        )

    def test_put_with_too_much_work_in_flight_changes_nothing(self):
        # Arrange
        self._with_list(located(1), located(2, "US"))

        # Act
        with patch(ADMISSION, side_effect=UsageWorkInProgressError("busy")):
            response, _delay = self._put({"countries": ["DE"]})

        # Assert
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["code"], "usage_work_in_progress")
        self.assertEqual(RecruitingListEntry.objects.count(), 2)
        self.assertFalse(AgentConversationMessage.objects.exists())

    def test_put_keeps_brief_marks_on_unchanged_filters(self):
        # Arrange
        RecruitingListService().apply_brief_filters(
            self.conversation, {"countries": ("DE", "FR"), "experience": ("0-5",)}
        )

        # Act
        response, _delay = self._put(GERMANY_INDUSTRY)

        # Assert: experience was cleared, countries kept as the brief set them.
        self.assertEqual(response.data["filters_from_brief"], ["countries"])
        listed = self.client.get(self._url("list/"))
        self.assertEqual(listed.data["filters_from_brief"], ["countries"])
        self.assertEqual(listed.data["filters"]["experience"], [])
        self.assertTrue(listed.data["filters_editable"])

    def test_put_while_a_turn_runs_is_409_and_saves_nothing(self):
        # Arrange
        with patch(DELAY):
            self.client.post(
                self._url("messages/"), {"message": "Hiring"}, format="json"
            )

        # Act
        response, _delay = self._put(GERMANY_INDUSTRY)

        # Assert
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["code"], "turn_running")
        listed = self.client.get(self._url("list/"))
        self.assertEqual(listed.data["filters"]["countries"], [])

    def test_put_with_bad_filters_is_400_by_field(self):
        # Act
        response, _delay = self._put(
            {"countries": ["Germany"], "published_within_years": 4, "colour": "red"}
        )

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            set(response.data), {"countries", "published_within_years", "colour"}
        )
        self.assertFalse(AgentConversationMessage.objects.exists())

    @override_settings(RESEARCH_AI_RECRUITING_OPEN=True)
    def test_put_without_extended_access_is_403_but_the_list_shows_filters(self):
        # Arrange: a default-tier recruiter, no pass.
        user = get_user_model().objects.create_user(
            username="regular@researchhub_test.com",
            email="regular@researchhub_test.com",
        )
        onboard_recruiter(user)
        self.client.force_authenticate(user)
        chat_id = self.client.post(CHATS_URL, {}, format="json").data["conversation_id"]

        # Act
        response = self.client.put(
            f"{CHATS_URL}{chat_id}/filters/", GERMANY_INDUSTRY, format="json"
        )
        listed = self.client.get(f"{CHATS_URL}{chat_id}/list/")

        # Assert
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["code"], "recruiting_pass_required")
        self.assertFalse(listed.data["filters_editable"])
        self.assertIn("filters", listed.data)

    def test_someone_elses_chat_is_not_found(self):
        # Arrange
        other = get_user_model().objects.create_user(
            username="other@researchhub_test.com",
            email="other@researchhub_test.com",
            is_staff=True,
        )
        onboard_recruiter(other)
        self.client.force_authenticate(other)

        # Act
        response, _delay = self._put(GERMANY_INDUSTRY)

        # Assert
        self.assertEqual(response.status_code, 404)


class FakeInstitutions:
    def __init__(self, results=(), *, fail=False):
        self.results = list(results)
        self.fail = fail
        self.calls = []

    def _get(self, path, filters=None):
        self.calls.append((path, filters))
        if self.fail:
            raise requests.ConnectionError("down")
        return {"results": self.results}


@override_settings(**MODEL_SETTINGS)
class RecruitingInstitutionSearchViewTests(APITestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(
            username="owner@researchhub_test.com",
            email="owner@researchhub_test.com",
            is_staff=True,
        )
        onboard_recruiter(user)
        self.client.force_authenticate(user)

    def _get(self, query, client):
        with patch(
            "research_ai.services.recruiting_chat.institution_search.OpenAlex",
            return_value=client,
        ):
            return self.client.get(INSTITUTIONS_URL, {"q": query})

    def test_returns_institutions_with_bare_ids(self):
        # Arrange
        client = FakeInstitutions(
            [
                {
                    "id": "https://openalex.org/I1234",
                    "display_name": "Example University",
                    "country_code": "US",
                    "type": "education",
                }
            ]
        )

        # Act
        response = self._get("exam", client)

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            {
                "results": [
                    {
                        "id": "I1234",
                        "name": "Example University",
                        "country": "US",
                        "type": "education",
                    }
                ]
            },
        )
        path, params = client.calls[0]
        self.assertEqual(
            (path, params["search"], params["per-page"]), ("institutions", "exam", 10)
        )

    def test_a_one_character_query_is_400(self):
        # Act
        response = self._get("e", FakeInstitutions())

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertIn("q", response.data)

    def test_openalex_failing_is_502(self):
        # Act
        response = self._get("example", FakeInstitutions(fail=True))

        # Assert
        self.assertEqual(response.status_code, 502)

    def test_requires_recruiting_access(self):
        # Arrange
        self.client.force_authenticate(None)

        # Act
        response = self.client.get(INSTITUTIONS_URL, {"q": "example"})

        # Assert
        self.assertEqual(response.status_code, 401)
