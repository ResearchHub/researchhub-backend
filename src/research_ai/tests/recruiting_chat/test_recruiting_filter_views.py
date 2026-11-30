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


def _hit(bare, name, hint="Example City, Germany"):
    """One ``/autocomplete/institutions`` result, as OpenAlex shapes it."""
    return {
        "id": f"https://openalex.org/{bare}",
        "short_id": f"institutions/{bare}",
        "display_name": name,
        "hint": hint,
        "entity_type": "institution",
        "filter_key": "authorships.institutions.lineage",
    }


def _institution(bare, name, country="DE", kind="education"):
    return {
        "id": f"https://openalex.org/{bare}",
        "display_name": name,
        "country_code": country,
        "type": kind,
    }


class FakeInstitutions:
    """Answers the autocomplete, the id lookup and the word search.

    ``fail`` names the paths whose requests raise.
    """

    def __init__(self, *, autocomplete=(), records=(), search=(), fail=()):
        self.autocomplete = list(autocomplete)
        self.records = {r["id"].rsplit("/", 1)[-1]: r for r in records}
        self.search = list(search)
        self.fail = set(fail)
        self.calls = []

    def _get(self, path, filters=None):
        filters = dict(filters or {})
        kind = (
            "autocomplete"
            if path == "autocomplete/institutions"
            else "lookup"
            if "filter" in filters
            else "search"
        )
        self.calls.append((kind, filters))
        if kind in self.fail:
            raise requests.ConnectionError(f"{kind} down")
        if kind == "autocomplete":
            return {"results": self.autocomplete}
        if kind == "lookup":
            ids = filters["filter"].removeprefix("openalex:").split("|")
            # Deliberately not in the order asked for.
            return {
                "results": [self.records[i] for i in reversed(ids) if i in self.records]
            }
        return {"results": self.search}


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

    def test_a_partial_name_finds_institutions_by_prefix_in_autocomplete_order(self):
        # Arrange
        client = FakeInstitutions(
            autocomplete=[
                _hit("I1", "Example University"),
                _hit("I2", "Example University Hospital"),
            ],
            records=[
                _institution("I1", "Example University"),
                _institution("I2", "Example University Hospital", kind="healthcare"),
            ],
        )

        # Act
        response = self._get("Examp", client)

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            {
                "results": [
                    {
                        "id": "I1",
                        "name": "Example University",
                        "country": "DE",
                        "type": "education",
                    },
                    {
                        "id": "I2",
                        "name": "Example University Hospital",
                        "country": "DE",
                        "type": "healthcare",
                    },
                ]
            },
        )
        kinds = [kind for kind, _params in client.calls]
        self.assertEqual(kinds, ["autocomplete", "lookup"])
        self.assertEqual(client.calls[0][1]["q"], "Examp")
        self.assertEqual(client.calls[1][1]["filter"], "openalex:I1|I2")

    def test_autocomplete_hits_are_capped_at_ten(self):
        # Arrange
        hits = [_hit(f"I{i}", f"Example Institute {i}") for i in range(1, 13)]
        client = FakeInstitutions(autocomplete=hits)

        # Act
        response = self._get("Example", client)

        # Assert
        self.assertEqual(len(response.data["results"]), 10)

    def test_with_no_prefix_match_the_word_search_is_used(self):
        # Arrange
        client = FakeInstitutions(
            search=[_institution("I1234", "Example University", country="US")]
        )

        # Act
        response = self._get("university of example", client)

        # Assert
        self.assertEqual(
            response.data["results"],
            [
                {
                    "id": "I1234",
                    "name": "Example University",
                    "country": "US",
                    "type": "education",
                }
            ],
        )
        path, params = client.calls[-1]
        self.assertEqual(
            (path, params["search"], params["per-page"]),
            ("search", "university of example", 10),
        )

    def test_a_failed_detail_lookup_still_returns_the_hits(self):
        # Arrange
        client = FakeInstitutions(
            autocomplete=[_hit("I1", "Example University")], fail={"lookup"}
        )

        # Act
        response = self._get("Examp", client)

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data["results"],
            [{"id": "I1", "name": "Example University", "country": None, "type": None}],
        )

    def test_a_failed_autocomplete_falls_back_to_the_word_search(self):
        # Arrange
        client = FakeInstitutions(
            search=[_institution("I1", "Example University")], fail={"autocomplete"}
        )

        # Act
        response = self._get("Example", client)

        # Assert
        self.assertEqual([r["id"] for r in response.data["results"]], ["I1"])

    def test_a_one_character_query_is_400(self):
        # Act
        response = self._get("e", FakeInstitutions())

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertIn("q", response.data)

    def test_openalex_failing_is_502(self):
        # Act
        response = self._get(
            "example", FakeInstitutions(fail={"autocomplete", "search"})
        )

        # Assert
        self.assertEqual(response.status_code, 502)

    def test_requires_recruiting_access(self):
        # Arrange
        self.client.force_authenticate(None)

        # Act
        response = self.client.get(INSTITUTIONS_URL, {"q": "example"})

        # Assert
        self.assertEqual(response.status_code, 401)


FILTER_OPTIONS_URL = "/api/research_ai/recruiting/filter-options/"


@override_settings(**MODEL_SETTINGS)
class RecruitingFilterOptionsViewTests(APITestCase):
    def setUp(self):
        self.recruiter = get_user_model().objects.create_user(
            username="owner@researchhub_test.com",
            email="owner@researchhub_test.com",
            is_staff=True,
        )
        onboard_recruiter(self.recruiter)

    def test_returns_countries_chips_and_named_regions(self):
        # Arrange
        self.client.force_authenticate(self.recruiter)

        # Act
        response = self.client.get(FILTER_OPTIONS_URL)

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.data), {"countries", "regions", "named_regions"})
        self.assertIn({"code": "DE", "name": "Germany"}, response.data["countries"])
        self.assertEqual(
            [(r["id"], r["label"]) for r in response.data["regions"]],
            [
                ("us", "US"),
                ("uk", "UK"),
                ("ca", "Canada"),
                ("eu", "EU"),
            ],
        )
        self.assertEqual(
            [(r["id"], r["label"]) for r in response.data["named_regions"]],
            [
                ("eu", "EU"),
                ("europe", "Europe"),
                ("north-america", "North America"),
                ("asia-pacific", "Asia-Pacific"),
            ],
        )
        for region in response.data["regions"] + response.data["named_regions"]:
            self.assertEqual(set(region), {"id", "label", "countries"})

    def test_needs_the_same_access_as_the_institution_search(self):
        # Arrange
        not_onboarded = get_user_model().objects.create_user(
            username="newstaff@researchhub_test.com",
            email="newstaff@researchhub_test.com",
            is_staff=True,
        )
        regular = get_user_model().objects.create_user(
            username="regular@researchhub_test.com",
            email="regular@researchhub_test.com",
        )
        cases = (
            (None, 401),
            (not_onboarded, 403),
            (regular, 403),
            (self.recruiter, 200),
        )

        for user, expected in cases:
            with self.subTest(user=getattr(user, "email", None)):
                self.client.force_authenticate(user)

                # Act
                options = self.client.get(FILTER_OPTIONS_URL)
                institutions = self.client.get(
                    "/api/research_ai/recruiting/institutions/", {"q": "x"}
                )

                # Assert: same refusal as the institution search, which
                # answers a granted user's one-character query with 400.
                self.assertEqual(options.status_code, expected)
                if expected != 200:
                    self.assertEqual(institutions.status_code, expected)
                    self.assertEqual(
                        options.data.get("code"), institutions.data.get("code")
                    )
