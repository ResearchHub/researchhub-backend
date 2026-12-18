from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import override_settings
from rest_framework.test import APITestCase

from research_ai.models import RecruitingFeedback
from research_ai.services.recruiting_chat.limits import FREE_VISIBLE_PEOPLE
from research_ai.services.recruiting_chat.service import RecruitingChatService

MODEL_SETTINGS = {
    "ANTHROPIC_AWS_WORKSPACE_ID": "ws-test",
    "AWS_REGION_NAME": "us-east-1",
    "OPENROUTER_API_KEY": "or-test",
}

CHATS_URL = "/api/research_ai/recruiting/chats/"
FEEDBACK_URL = "/api/research_ai/recruiting/feedback/"


def _user(name, **fields):
    return get_user_model().objects.create_user(
        username=f"{name}@researchhub_test.com",
        email=f"{name}@researchhub_test.com",
        **fields,
    )


def _person(index):
    return {
        "openalex_id": f"A{index}",
        "name": f"Person{index} Placeholder",
        "institution": "Institute Placeholder",
        "country": "NL",
        "h_index": 20,
        "works_count": 80,
        "cited_by_count": 900,
        "matched_works": [
            {"title": f"Paper {index}", "url": f"https://doi.org/10.1/{index}"}
        ],
    }


def _chat(user, people=0):
    """A recruiting chat of ``user`` whose list holds ``people`` people."""
    service = RecruitingChatService()
    conversation = service.create_conversation(user, title="Protein chemists")
    if people:
        found = [_person(i) for i in range(1, people + 1)]
        service.lists.record_candidates(conversation, found)
        service.lists.set_list(
            conversation,
            [{"openalex_id": p["openalex_id"], "reason": "Fits."} for p in found],
        )
    return conversation


@override_settings(**MODEL_SETTINGS)
class RecruitingPersonFeedbackTests(APITestCase):
    def setUp(self):
        # Staff see every list in full.
        self.owner = _user("owner", is_staff=True)
        self.client.force_authenticate(self.owner)
        self.chat = _chat(self.owner, people=3)

    def _url(self, openalex_id, chat=None):
        chat = chat or self.chat
        return f"{CHATS_URL}{chat.id}/list/people/{openalex_id}/feedback/"

    def _listed(self, openalex_id):
        people = self.client.get(f"{CHATS_URL}{self.chat.id}/list/").data["people"]
        return next(p for p in people if p["openalex_id"] == openalex_id)

    def test_feedback_is_saved_and_the_list_sends_it_back(self):
        # Act
        response = self.client.put(
            self._url("A2"),
            {"verdict": "not_a_fit", "comment": "  Moved to industry in 2024. "},
            format="json",
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["feedback"]["verdict"], "not_a_fit")
        self.assertEqual(
            response.data["feedback"]["comment"], "Moved to industry in 2024."
        )
        listed = self._listed("A2")["feedback"]
        self.assertEqual(listed["verdict"], "not_a_fit")
        self.assertEqual(listed["comment"], "Moved to industry in 2024.")
        self.assertIsNone(self._listed("A1")["feedback"])

    def test_feedback_keeps_who_was_listed_and_why(self):
        # Act
        self.client.put(self._url("A2"), {"verdict": "good_fit"}, format="json")

        # Assert
        feedback = RecruitingFeedback.objects.get()
        self.assertEqual(feedback.user, self.owner)
        self.assertEqual(feedback.conversation, self.chat)
        self.assertEqual(feedback.context["name"], "Person2 Placeholder")
        self.assertEqual(feedback.context["institution"], "Institute Placeholder")
        self.assertEqual(feedback.context["rank"], 2)
        self.assertEqual(feedback.context["reason"], "Fits.")

    def test_saving_again_replaces_and_saving_nothing_clears(self):
        # Arrange
        self.client.put(self._url("A1"), {"verdict": "good_fit"}, format="json")

        # Act
        replaced = self.client.put(
            self._url("A1"), {"comment": "Strong on cryo-EM."}, format="json"
        )
        count_after_replace = RecruitingFeedback.objects.count()
        cleared = self.client.put(
            self._url("A1"), {"verdict": "", "comment": " "}, format="json"
        )

        # Assert
        self.assertEqual(replaced.data["feedback"]["verdict"], "")
        self.assertEqual(replaced.data["feedback"]["comment"], "Strong on cryo-EM.")
        self.assertEqual(count_after_replace, 1)
        self.assertEqual(cleared.status_code, 200)
        self.assertIsNone(cleared.data["feedback"])
        self.assertFalse(RecruitingFeedback.objects.exists())

    def test_feedback_does_not_change_the_list(self):
        # Arrange
        before = self.client.get(f"{CHATS_URL}{self.chat.id}/list/").data["version"]

        # Act
        self.client.put(self._url("A1"), {"verdict": "not_a_fit"}, format="json")

        # Assert
        after = self.client.get(f"{CHATS_URL}{self.chat.id}/list/").data
        self.assertEqual(after["version"], before)
        self.assertEqual(len(after["people"]), 3)

    def test_values_it_does_not_accept_are_refused(self):
        # Act
        bad_verdict = self.client.put(
            self._url("A1"), {"verdict": "maybe"}, format="json"
        )
        too_long = self.client.put(
            self._url("A1"), {"comment": "x" * 2001}, format="json"
        )
        wrong_types = self.client.put(
            self._url("A1"), {"verdict": ["good_fit"], "comment": 7}, format="json"
        )

        # Assert
        self.assertEqual(bad_verdict.status_code, 400)
        self.assertIn("verdict", bad_verdict.data)
        self.assertEqual(wrong_types.status_code, 400)
        self.assertIn("verdict", wrong_types.data)
        self.assertIn("comment", wrong_types.data)
        self.assertEqual(too_long.status_code, 400)
        self.assertIn("comment", too_long.data)
        self.assertFalse(RecruitingFeedback.objects.exists())

    def test_a_body_that_is_not_an_object_is_refused(self):
        # Act
        response = self.client.put(self._url("A1"), ["good_fit"], format="json")

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertFalse(RecruitingFeedback.objects.exists())

    def test_someone_not_on_the_list_is_not_found(self):
        # Arrange
        self.client.delete(f"{CHATS_URL}{self.chat.id}/list/people/A3/")

        # Act
        unknown = self.client.put(
            self._url("A9"), {"verdict": "good_fit"}, format="json"
        )
        removed = self.client.put(
            self._url("A3"), {"verdict": "good_fit"}, format="json"
        )

        # Assert
        self.assertEqual(unknown.status_code, 404)
        self.assertEqual(removed.status_code, 404)

    def test_someone_elses_search_is_not_found(self):
        # Arrange
        self.client.force_authenticate(_user("other"))

        # Act
        response = self.client.put(
            self._url("A1"), {"verdict": "good_fit"}, format="json"
        )

        # Assert
        self.assertEqual(response.status_code, 404)
        self.assertFalse(RecruitingFeedback.objects.exists())

    def test_a_free_account_gives_feedback_only_on_people_it_sees(self):
        # Arrange
        free = _user("free")
        chat = _chat(free, people=FREE_VISIBLE_PEOPLE + 2)
        self.client.force_authenticate(free)

        # Act
        seen = self.client.put(
            self._url(f"A{FREE_VISIBLE_PEOPLE}", chat),
            {"verdict": "good_fit"},
            format="json",
        )
        unseen = self.client.put(
            self._url(f"A{FREE_VISIBLE_PEOPLE + 1}", chat),
            {"verdict": "good_fit"},
            format="json",
        )

        # Assert
        self.assertEqual(seen.status_code, 200)
        self.assertEqual(unseen.status_code, 404)

    def test_requires_authentication(self):
        # Arrange
        self.client.force_authenticate(None)

        # Act
        response = self.client.put(
            self._url("A1"), {"verdict": "good_fit"}, format="json"
        )

        # Assert
        self.assertEqual(response.status_code, 401)


@override_settings(**MODEL_SETTINGS)
class RecruitingFeedbackNoteTests(APITestCase):
    def setUp(self):
        self.owner = _user("owner", is_staff=True)
        self.client.force_authenticate(self.owner)

    def test_a_note_about_a_search_keeps_what_was_on_screen(self):
        # Arrange
        chat = _chat(self.owner, people=3)

        # Act
        response = self.client.post(
            FEEDBACK_URL,
            {"comment": "Too many people from one lab.", "conversation_id": chat.id},
            format="json",
        )

        # Assert
        self.assertEqual(response.status_code, 201)
        feedback = RecruitingFeedback.objects.get()
        self.assertEqual(feedback.user, self.owner)
        self.assertEqual(feedback.conversation, chat)
        self.assertEqual(feedback.openalex_id, "")
        self.assertEqual(feedback.comment, "Too many people from one lab.")
        self.assertEqual(feedback.context["title"], "Protein chemists")
        self.assertEqual(feedback.context["people_shown"], 3)

    def test_a_note_about_the_tool_needs_no_search_and_each_is_kept(self):
        # Act
        first = self.client.post(
            FEEDBACK_URL, {"comment": "I want to filter by city."}, format="json"
        )
        second = self.client.post(
            FEEDBACK_URL, {"comment": "Export to our ATS."}, format="json"
        )

        # Assert
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        notes = RecruitingFeedback.objects.order_by("id")
        self.assertEqual(notes.count(), 2)
        self.assertIsNone(notes[0].conversation)

    def test_an_empty_note_is_refused(self):
        # Act
        response = self.client.post(FEEDBACK_URL, {"comment": "   "}, format="json")

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertIn("comment", response.data)
        self.assertFalse(RecruitingFeedback.objects.exists())

    def test_a_note_that_is_not_an_object_is_refused(self):
        # Act
        response = self.client.post(FEEDBACK_URL, ["Looks good."], format="json")

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertFalse(RecruitingFeedback.objects.exists())

    def test_a_note_about_someone_elses_search_is_not_found(self):
        # Arrange
        chat = _chat(_user("other"), people=1)

        # Act
        response = self.client.post(
            FEEDBACK_URL,
            {"comment": "Looks good.", "conversation_id": chat.id},
            format="json",
        )

        # Assert
        self.assertEqual(response.status_code, 404)
        self.assertFalse(RecruitingFeedback.objects.exists())

    def test_a_search_id_that_is_not_a_number_is_refused(self):
        # Act
        response = self.client.post(
            FEEDBACK_URL,
            {"comment": "Looks good.", "conversation_id": "latest"},
            format="json",
        )

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertIn("conversation_id", response.data)

    def test_requires_authentication(self):
        # Arrange
        self.client.force_authenticate(None)

        # Act
        response = self.client.post(FEEDBACK_URL, {"comment": "Hi."}, format="json")

        # Assert
        self.assertEqual(response.status_code, 401)


@override_settings(**MODEL_SETTINGS)
class RecruitingFeedbackCommandTests(APITestCase):
    def test_the_command_prints_every_kind(self):
        # Arrange
        owner = _user("owner", is_staff=True)
        self.client.force_authenticate(owner)
        chat = _chat(owner, people=2)
        self.client.put(
            f"{CHATS_URL}{chat.id}/list/people/A2/feedback/",
            {"verdict": "not_a_fit", "comment": "Retired."},
            format="json",
        )
        self.client.post(FEEDBACK_URL, {"comment": "Add a city filter."}, format="json")
        self.client.post(
            FEEDBACK_URL,
            {"comment": "Too senior overall.", "conversation_id": chat.id},
            format="json",
        )
        out = StringIO()

        # Act
        call_command("recruiting_feedback", stdout=out)

        # Assert
        printed = out.getvalue()
        self.assertIn("Person2 Placeholder (A2, rank 2, Institute", printed)
        self.assertIn("verdict: Not a fit", printed)
        self.assertIn("comment: Retired.", printed)
        self.assertIn("the tool", printed)
        self.assertIn("comment: Add a city filter.", printed)
        self.assertIn(f"search {chat.id}: the search (2 people shown)", printed)
        self.assertIn("comment: Too senior overall.", printed)
        self.assertIn("3 in the last 30 days.", printed)
