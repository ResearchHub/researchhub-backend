from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase

from research_ai.models import OpenAlexCardDecision
from research_ai.services.assistant_chat import AssistantChatService
from research_ai.tests.agent.persistence_test_helpers import (
    FakeProvider,
    text_turn,
    tool_turn,
)
from research_ai.tests.assistant_chat.test_assistant_chat_service import MODEL_SETTINGS
from user.models import ResearcherProfile
from utils.openalex import OpenAlex


def record(identifier):
    return {"openalex_author_id": identifier, "display_name": "Jane Smith"}


@override_settings(**MODEL_SETTINGS)
class OpenAlexDecisionTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="decision@example.org",
            email="decision@example.org",
            password="password",
            is_staff=True,
        )
        self.client.force_authenticate(self.user)
        self.service = AssistantChatService()
        self.chat = self.service.create_conversation(self.user)
        self.ids = ["A1", "A2"]
        self.account = ResearcherProfile.objects.create(
            user=self.user,
            openalex_author_ids=self.ids,
            authors=[record(i) for i in self.ids],
        )

    def propose(self, tool="propose_openalex_removal", ids=None):
        execution = self.service.submit_message(
            self.chat, "Please check these records."
        )
        provider = FakeProvider(
            [
                tool_turn("t1", tool, {"openalex_author_ids": ids or self.ids}),
                text_turn("Please review."),
            ]
        )
        with patch.object(
            OpenAlex,
            "get_author",
            side_effect=lambda i: {"id": i, "display_name": "Jane Smith"},
        ):
            AssistantChatService(provider=provider).run_turn(execution.pk)
        return execution.pk

    def decide(self, pk, choices, intent="remove", expected=None):
        return self.client.post(
            f"/api/research_ai/executions/{pk}/openalex-decision/",
            {
                "intent": intent,
                "choices": choices,
                "expected_ids": self.ids if expected is None else expected,
            },
            format="json",
        )

    def test_partial_removal_survives_reload_and_settings_changes(self):
        # Arrange
        pk = self.propose()
        # Act
        saved = self.decide(pk, {"A1": False, "A2": True})
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(ResearcherProfile.selected_author_ids(self.user.pk), ["A2"])
        self.account.delete()
        replay = self.decide(pk, {"A1": True, "A2": False})
        # Assert
        outcomes = {"A1": "removed", "A2": "kept"}
        self.assertEqual(saved.data["outcomes"], outcomes)
        self.assertEqual(replay.data, {"outcomes": outcomes, "authors": []})
        self.assertFalse(ResearcherProfile.objects.exists())
        for suffix in ("", "?activity=live"):
            chat = self.client.get(
                f"/api/research_ai/assistant/chats/{self.chat.pk}/{suffix}"
            )
            self.assertEqual(
                chat.data["executions"][0]["openalex_decisions"], {"remove": outcomes}
            )

    def test_link_and_skip_persist_without_reapplying_after_disconnect(self):
        # Arrange
        pk = self.propose("suggest_openalex_records", ["A3", "A4"])
        # Act
        with patch.object(
            OpenAlex,
            "get_author",
            return_value={"id": "A3", "display_name": "Jane Smith"},
        ) as fetch:
            response = self.decide(pk, {"A3": True, "A4": False}, "link")
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(
                ResearcherProfile.selected_author_ids(self.user.pk), ["A1", "A2", "A3"]
            )
            self.account.delete()
            retry = self.decide(pk, {"A3": True, "A4": False}, "link")
        # Assert
        fetch.assert_called_once_with("A3")
        self.assertEqual(response.data["outcomes"], {"A3": "linked", "A4": "skipped"})
        self.assertEqual(retry.data["authors"], [])

    def test_stale_edit_rolls_back_decision_and_allows_retry(self):
        # Arrange
        pk = self.propose()
        # Act
        stale = self.decide(pk, {"A1": False, "A2": True}, expected=["A1", "A2", "A9"])
        # Assert
        self.assertEqual(stale.status_code, 409)
        self.assertFalse(OpenAlexCardDecision.objects.exists())
        self.assertEqual(ResearcherProfile.selected_author_ids(self.user.pk), self.ids)
        kept = self.decide(pk, {"A1": True, "A2": True})
        self.assertEqual(kept.data["outcomes"], {"A1": "kept", "A2": "kept"})

    def test_card_must_match_completed_tool_and_account(self):
        # Arrange
        pk = self.propose()
        other = get_user_model().objects.create_user(
            username="other@example.org", email="other@example.org", password="password"
        )
        # Act & Assert
        self.assertEqual(self.decide(pk, {"A1": False}).status_code, 400)
        self.assertEqual(self.decide(pk, {"A1": False, "A7": True}).status_code, 400)
        self.assertEqual(
            self.decide(pk, {"A1": False, "A2": False}, "link").status_code, 400
        )
        self.client.force_authenticate(other)
        self.assertEqual(self.decide(pk, {"A1": False, "A2": False}).status_code, 404)
        self.client.force_authenticate(self.user)
        self.service.delete_conversation(self.chat)
        self.assertEqual(self.decide(pk, {"A1": False, "A2": False}).status_code, 404)
        self.assertFalse(OpenAlexCardDecision.objects.exists())
        self.assertEqual(ResearcherProfile.selected_author_ids(self.user.pk), self.ids)
