import csv
import io
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase

from research_ai.models import AgentConversation, AgentExecution
from research_ai.services.assistant_chat import AssistantChatService
from research_ai.services.recruiting_chat.service import (
    WORKFLOW,
    RecruitingChatService,
)
from research_ai.tests.recruiting_chat.helpers import onboard_recruiter

MODEL_SETTINGS = {
    "ANTHROPIC_AWS_WORKSPACE_ID": "ws-test",
    "AWS_REGION_NAME": "us-east-1",
    "OPENROUTER_API_KEY": "or-test",
}

CHATS_URL = "/api/research_ai/recruiting/chats/"


def _person(index):
    return {
        "openalex_id": f"A{index}",
        "name": f"Person{index} Placeholder",
        "institution": "Institute Placeholder",
        "country": "NL",
        "orcid": f"0000-0000-0000-000{index}",
        "h_index": 20,
        "works_count": 80,
        "cited_by_count": 900,
        "matched_works": [
            {"title": f"Paper {index}", "url": f"https://doi.org/10.1/{index}"}
        ],
    }


@override_settings(**MODEL_SETTINGS)
class RecruitingChatViewTests(APITestCase):
    def setUp(self):
        user_model = get_user_model()
        self.owner = user_model.objects.create_user(
            username="owner@researchhub_test.com",
            password="password",
            email="owner@researchhub_test.com",
            is_staff=True,
        )
        self.other = user_model.objects.create_user(
            username="other@researchhub_test.com",
            password="password",
            email="other@researchhub_test.com",
            moderator=True,
        )
        onboard_recruiter(self.owner)
        onboard_recruiter(self.other)
        # Default Research AI tier: may not onboard while Scientist Finder is closed.
        self.regular_user = user_model.objects.create_user(
            username="regular@researchhub_test.com",
            password="password",
            email="regular@researchhub_test.com",
        )
        # Privileged, so may onboard, but has not.
        self.new_staff = user_model.objects.create_user(
            username="newstaff@researchhub_test.com",
            password="password",
            email="newstaff@researchhub_test.com",
            is_staff=True,
        )

    def _chat_url(self, conversation_id, suffix=""):
        return f"{CHATS_URL}{conversation_id}/{suffix}"

    def _create_chat_id(self, **payload):
        response = self.client.post(CHATS_URL, payload, format="json")
        self.assertEqual(response.status_code, 201)
        return response.data["conversation_id"]

    def _post_message(self, conversation_id, text="Hiring a protein chemist"):
        with patch("research_ai.tasks.run_notebook_chat_turn_task.delay") as delay:
            response = self.client.post(
                self._chat_url(conversation_id, "messages/"),
                {"message": text},
                format="json",
            )
        return response, delay

    def _with_list(self, conversation_id, *indexes):
        """Give the owner's chat a list as the agent would have built it."""
        conversation = AgentConversation.objects.get(id=conversation_id)
        lists = RecruitingChatService().lists
        lists.record_candidates(conversation, [_person(i) for i in indexes])
        lists.set_list(
            conversation,
            [{"openalex_id": f"A{i}", "reason": f"Reason {i}."} for i in indexes],
        )
        return conversation

    # -- access ---------------------------------------------------------------

    def test_requires_authentication(self):
        # Act
        response = self.client.get(CHATS_URL)

        # Assert
        self.assertEqual(response.status_code, 401)

    def _endpoints(self, chat_id):
        return (
            ("get", CHATS_URL),
            ("post", CHATS_URL),
            ("get", self._chat_url(chat_id)),
            ("patch", self._chat_url(chat_id)),
            ("delete", self._chat_url(chat_id)),
            ("post", self._chat_url(chat_id, "messages/")),
            ("post", self._chat_url(chat_id, "cancel/")),
            ("get", self._chat_url(chat_id, "list/")),
            ("get", self._chat_url(chat_id, "list/export/")),
            ("delete", self._chat_url(chat_id, "list/people/A1/")),
        )

    def _assert_refused_everywhere(self, user, chat_id, code):
        self.client.force_authenticate(user)
        for method, url in self._endpoints(chat_id):
            with self.subTest(user=user.email, method=method, url=url):
                # Act
                response = getattr(self.client, method)(
                    url, {"title": "x", "message": "x"}, format="json"
                )

                # Assert
                self.assertEqual(response.status_code, 403)
                body = response.json()
                self.assertEqual(body["code"], code)
                self.assertTrue(body["detail"])

    def test_users_who_may_not_onboard_are_refused_everywhere(self):
        # Arrange: a default-tier user while Scientist Finder is closed.
        self.client.force_authenticate(self.owner)
        chat_id = self._create_chat_id()

        # Act / Assert
        self._assert_refused_everywhere(
            self.regular_user, chat_id, "recruiting_unavailable"
        )

    def test_users_who_have_not_onboarded_are_refused_everywhere(self):
        # Arrange
        self.client.force_authenticate(self.owner)
        chat_id = self._create_chat_id()

        # Act / Assert
        self._assert_refused_everywhere(
            self.new_staff, chat_id, "recruiting_onboarding_required"
        )

    @override_settings(RESEARCH_AI_RECRUITING_OPEN=True)
    def test_with_recruiting_open_default_users_must_still_onboard(self):
        # Arrange
        self.client.force_authenticate(self.owner)
        chat_id = self._create_chat_id()

        # Act / Assert
        self._assert_refused_everywhere(
            self.regular_user, chat_id, "recruiting_onboarding_required"
        )

    @override_settings(RESEARCH_AI_RECRUITING_OPEN=True)
    def test_with_recruiting_open_blocked_users_are_refused_even_if_onboarded(self):
        # Arrange
        self.client.force_authenticate(self.owner)
        chat_id = self._create_chat_id()
        onboard_recruiter(self.regular_user)
        self.regular_user.probable_spammer = True
        self.regular_user.save(update_fields=["probable_spammer"])

        # Act / Assert
        self._assert_refused_everywhere(
            self.regular_user, chat_id, "recruiting_unavailable"
        )

    def test_a_profile_alone_is_not_enough_while_recruiting_is_closed(self):
        # Arrange: onboarded while open, then Scientist Finder closed again.
        self.client.force_authenticate(self.owner)
        chat_id = self._create_chat_id()
        onboard_recruiter(self.regular_user)

        # Act / Assert
        self._assert_refused_everywhere(
            self.regular_user, chat_id, "recruiting_unavailable"
        )

    def test_an_onboarded_user_gets_through_everywhere(self):
        # Arrange
        self.client.force_authenticate(self.owner)
        chat_id = self._create_chat_id()
        self._with_list(chat_id, 1)
        chat_url = self._chat_url(chat_id)
        # Deleting the chat goes last, once its turn was cancelled.
        expected = [
            ("get", CHATS_URL, 200),
            ("post", CHATS_URL, 201),
            ("get", chat_url, 200),
            ("patch", chat_url, 200),
            ("post", self._chat_url(chat_id, "messages/"), 202),
            ("post", self._chat_url(chat_id, "cancel/"), 200),
            ("get", self._chat_url(chat_id, "list/"), 200),
            ("get", self._chat_url(chat_id, "list/export/"), 200),
            ("delete", self._chat_url(chat_id, "list/people/A1/"), 200),
            ("delete", chat_url, 204),
        ]
        self.assertEqual(
            {(method, url) for method, url, _status in expected},
            set(self._endpoints(chat_id)),
        )

        with patch("research_ai.tasks.run_notebook_chat_turn_task.delay"):
            for method, url, status_code in expected:
                with self.subTest(method=method, url=url):
                    # Act
                    response = getattr(self.client, method)(
                        url, {"title": "x", "message": "x"}, format="json"
                    )

                    # Assert
                    self.assertEqual(response.status_code, status_code)

    @override_settings(RESEARCH_AI_RECRUITING_OPEN=True)
    def test_with_recruiting_open_an_onboarded_default_user_may_use_it(self):
        # Arrange
        onboard_recruiter(self.regular_user)
        self.client.force_authenticate(self.regular_user)

        # Act
        created = self.client.post(CHATS_URL, {}, format="json")
        read = self.client.get(self._chat_url(created.data["conversation_id"]))

        # Assert
        self.assertEqual(created.status_code, 201)
        self.assertEqual(read.status_code, 200)

    def test_moderators_and_staff_may_use_it(self):
        # Arrange
        self.client.force_authenticate(self.other)

        # Act
        response = self.client.post(CHATS_URL, {}, format="json")

        # Assert
        self.assertEqual(response.status_code, 201)

    # -- chats --------------------------------------------------------------------

    def test_create_returns_an_empty_chat_with_an_empty_list_summary(self):
        # Arrange
        self.client.force_authenticate(self.owner)

        # Act
        response = self.client.post(CHATS_URL, {"title": "Chemist"}, format="json")

        # Assert
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["title"], "Chemist")
        self.assertEqual(response.data["messages"], [])
        self.assertEqual(
            response.data["list"], {"version": 0, "updated_date": None, "count": 0}
        )
        self.assertEqual(
            AgentConversation.objects.get(id=response.data["conversation_id"]).workflow,
            WORKFLOW,
        )

    def test_list_chats_is_scoped_to_the_user_and_the_workflow(self):
        # Arrange
        self.client.force_authenticate(self.owner)
        mine = self._create_chat_id()
        self._post_message(mine)
        AssistantChatService().create_conversation(self.owner)
        self.client.force_authenticate(self.other)
        self._create_chat_id()

        # Act
        self.client.force_authenticate(self.owner)
        response = self.client.get(CHATS_URL)

        # Assert
        (chat,) = response.data["chats"]
        self.assertEqual(chat["id"], mine)
        self.assertEqual(chat["title"], "Hiring a protein chemist")
        self.assertTrue(chat["has_active_turn"])

    def test_someone_elses_chat_is_not_found(self):
        # Arrange
        self.client.force_authenticate(self.owner)
        chat_id = self._create_chat_id()
        self._with_list(chat_id, 1)
        self.client.force_authenticate(self.other)

        for method, suffix in (
            ("get", ""),
            ("patch", ""),
            ("delete", ""),
            ("post", "messages/"),
            ("post", "cancel/"),
            ("get", "list/"),
            ("get", "list/export/"),
            ("delete", "list/people/A1/"),
        ):
            with self.subTest(method=method, suffix=suffix):
                # Act
                response = getattr(self.client, method)(
                    self._chat_url(chat_id, suffix),
                    {"title": "x", "message": "x"},
                    format="json",
                )

                # Assert
                self.assertEqual(response.status_code, 404)

    def test_an_assistant_chat_is_not_a_recruiting_chat(self):
        # Arrange
        assistant_chat = AssistantChatService().create_conversation(self.owner)
        self.client.force_authenticate(self.owner)

        # Act
        response = self.client.get(self._chat_url(assistant_chat.id))

        # Assert
        self.assertEqual(response.status_code, 404)

    def test_post_message_queues_a_turn(self):
        # Arrange
        self.client.force_authenticate(self.owner)
        chat_id = self._create_chat_id()

        # Act
        with (
            patch("research_ai.tasks.run_notebook_chat_turn_task.delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                self._chat_url(chat_id, "messages/"),
                {"message": "Hiring a protein chemist"},
                format="json",
            )

        # Assert
        self.assertEqual(response.status_code, 202)
        execution = AgentExecution.objects.get(id=response.data["execution_id"])
        self.assertEqual(execution.conversation_id, chat_id)
        delay.assert_called_once_with(execution.id)

    def test_rename_then_delete(self):
        # Arrange
        self.client.force_authenticate(self.owner)
        chat_id = self._create_chat_id()

        # Act
        renamed = self.client.patch(
            self._chat_url(chat_id), {"title": "Protein chemists"}, format="json"
        )
        deleted = self.client.delete(self._chat_url(chat_id))

        # Assert
        self.assertEqual(renamed.data["title"], "Protein chemists")
        self.assertEqual(deleted.status_code, 204)
        self.assertTrue(AgentConversation.objects.get(id=chat_id).is_removed)
        self.assertEqual(self.client.get(self._chat_url(chat_id)).status_code, 404)

    def test_delete_is_refused_while_a_turn_runs(self):
        # Arrange
        self.client.force_authenticate(self.owner)
        chat_id = self._create_chat_id()
        self._post_message(chat_id)

        # Act
        response = self.client.delete(self._chat_url(chat_id))

        # Assert
        self.assertEqual(response.status_code, 409)

    def test_cancel_stops_the_active_turn(self):
        # Arrange
        self.client.force_authenticate(self.owner)
        chat_id = self._create_chat_id()
        posted, _delay = self._post_message(chat_id)

        # Act
        response = self.client.post(self._chat_url(chat_id, "cancel/"))

        # Assert
        self.assertEqual(
            response.data,
            {"cancelled": True, "execution_id": posted.data["execution_id"]},
        )

    # -- the list -------------------------------------------------------------------

    def test_get_list_and_the_chat_carry_the_list_version(self):
        # Arrange
        self.client.force_authenticate(self.owner)
        chat_id = self._create_chat_id()
        self._with_list(chat_id, 1, 2)

        # Act
        listed = self.client.get(self._chat_url(chat_id, "list/"))
        chat = self.client.get(self._chat_url(chat_id))

        # Assert
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.data["version"], 1)
        self.assertEqual(
            [p["openalex_id"] for p in listed.data["people"]], ["A1", "A2"]
        )
        first = listed.data["people"][0]
        self.assertEqual(first["reason"], "Reason 1.")
        self.assertEqual(first["key_papers"][0]["url"], "https://doi.org/10.1/1")
        self.assertEqual(chat.data["list"]["version"], 1)
        self.assertEqual(chat.data["list"]["count"], 2)

    def test_remove_person_takes_them_off_and_bumps_the_version(self):
        # Arrange
        self.client.force_authenticate(self.owner)
        chat_id = self._create_chat_id()
        self._with_list(chat_id, 1, 2)

        # Act
        removed = self.client.delete(self._chat_url(chat_id, "list/people/A1/"))
        again = self.client.delete(self._chat_url(chat_id, "list/people/A1/"))
        listed = self.client.get(self._chat_url(chat_id, "list/"))

        # Assert
        self.assertEqual(removed.status_code, 200)
        self.assertEqual(removed.data["version"], 2)
        self.assertEqual(again.status_code, 404)
        self.assertEqual([p["openalex_id"] for p in listed.data["people"]], ["A2"])
        self.assertEqual(listed.data["removed"][0]["openalex_id"], "A1")

    def test_export_returns_csv_without_removed_people(self):
        # Arrange
        self.client.force_authenticate(self.owner)
        chat_id = self._create_chat_id()
        self._with_list(chat_id, 1, 2)
        self.client.delete(self._chat_url(chat_id, "list/people/A1/"))

        # Act
        response = self.client.get(self._chat_url(chat_id, "list/export/"))

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Type"].startswith("text/csv"))
        self.assertIn(
            f'filename="recruiting-list-{chat_id}.csv"',
            response["Content-Disposition"],
        )
        rows = list(csv.reader(io.StringIO(response.content.decode())))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][:2], ["1", "Person2 Placeholder"])
