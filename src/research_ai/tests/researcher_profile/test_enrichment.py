from dataclasses import replace
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.utils import timezone
from requests import Timeout
from rest_framework.test import APITestCase

from research_ai.models import Expert, LLMUsageEvent, ResearcherProfileEnrichment
from research_ai.services.agent.types import TurnUsage
from research_ai.services.notebook_chat.researcher_profile_tools import (
    ResearcherProfileToolset,
)
from research_ai.services.researcher_profile import agent as profile_agent
from research_ai.services.researcher_profile import enrichment_service
from research_ai.services.researcher_profile.enrichment_service import EnrichmentService
from research_ai.services.usage_budget import budget_status
from research_ai.services.usage_budget import service as budget_service
from research_ai.services.user_profile_tools import UserProfileToolset
from research_ai.tasks import (
    refresh_due_researcher_profiles,
    refresh_researcher_profile,
)
from research_ai.tests.researcher_profile.test_agent import FakeProvider, _text_turn
from user.models import ResearcherProfile
from user.services.researcher_profile_service import ResearcherProfileService
from utils.openalex import OpenAlex

URL = "/api/user/researcher-profile/"
AUTHOR = {
    "id": "https://openalex.org/A123",
    "display_name": "Lee",
    "topics": [{"display_name": "Ecology"}],
}
PROFILE = {
    "resolution": {"openalex_author_id": "A123", "openalex_author_ids": ["A123"]},
    "works": [{"title": "Paper"}],
    "capabilities": [{"name": "Imaging"}],
}


class UsageProvider(FakeProvider):
    """Reports a priced call for each turn it plays."""

    def complete(self, **kwargs):
        kwargs["on_usage"](TurnUsage(input_tokens=1000, output_tokens=100))
        return super().complete(**kwargs)


class ResearcherProfileEnrichmentTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="lee@example.org", email="lee@example.org", password="password"
        )
        self.client.force_authenticate(self.user)

    def select(self, identifier):
        ids = [identifier] if identifier else []
        return self.client.patch(URL, {"openalex_author_ids": ids}, format="json")

    def test_changed_selection_enqueues_once_after_commit(self):
        # Arrange
        with (
            patch.object(OpenAlex, "get_author", return_value=AUTHOR),
            patch.object(refresh_researcher_profile, "delay") as queue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            # Act
            self.select("A123")
            self.select("A123")
            queue.assert_not_called()
        # Assert
        queue.assert_called_once_with(ResearcherProfile.objects.get(user=self.user).pk)

    def test_blocked_user_can_select_without_running_ai(self):
        # Arrange
        with patch.object(OpenAlex, "get_author", return_value=AUTHOR):
            self.assertEqual(self.select("A123").status_code, 200)
        row = ResearcherProfile.objects.get(user=self.user)
        self.user.is_suspended = True
        self.user.save(update_fields=["is_suspended"])
        # Act
        with patch.object(OpenAlex, "get_author") as lookup:
            refresh_researcher_profile(row.pk)
        # Assert
        lookup.assert_not_called()
        self.assertEqual(row.ai_enrichment.profile, {})

    def test_refresh_is_claimed_once_and_exposed_instead_of_expert(self):
        # Arrange
        Expert.objects.create(
            email=self.user.email,
            registered_user=self.user,
            profile={"works": [{"title": "Wrong"}]},
        )
        row = ResearcherProfile.objects.create(
            user=self.user, openalex_author_ids=["A123"], authors=[]
        )
        tool = ResearcherProfileToolset(
            user=self.user, selected_author_ids=["A123"]
        ).build_tools()[0]
        public = UserProfileToolset(
            user=self.user, selected_author_ids=["A123"]
        ).build_tools()[0]
        self.assertEqual(tool.handler({})["profile"]["works"], [])
        self.assertEqual(public.handler({})["identifiers"]["openalex"], [AUTHOR["id"]])
        # Act
        with (
            patch.object(OpenAlex, "get_author", return_value=AUTHOR),
            patch.object(
                enrichment_service,
                "run_profile_agent",
                return_value=PROFILE,
            ) as build,
        ):
            refresh_researcher_profile(row.pk)
            refresh_researcher_profile(row.pk)
        # Assert
        build.assert_called_once()
        row.refresh_from_db()
        self.assertGreater(row.ai_enrichment.refresh_at, timezone.now())
        result = tool.handler({})["profile"]
        self.assertEqual(result["works"], PROFILE["works"])
        self.assertEqual(result["capabilities"], PROFILE["capabilities"])
        self.assertEqual(result["resolution"]["top_topics"], ["Ecology"])

    def test_old_build_cannot_overwrite_replacement(self):
        # Arrange
        row = ResearcherProfile.objects.create(
            user=self.user, openalex_author_ids=["A123"], authors=[]
        )
        client = Mock()
        client.get_author.side_effect = [AUTHOR, {**AUTHOR, "id": "A456"}]
        service = ResearcherProfileService(client)

        def replace(*args, **kwargs):
            service.select(self.user, ["A456"])
            return PROFILE

        # Act
        with patch.object(
            enrichment_service,
            "run_profile_agent",
            side_effect=replace,
        ):
            EnrichmentService(client).refresh(row.pk)
        # Assert
        row.refresh_from_db()
        self.assertEqual(row.openalex_author_ids, ["A456"])
        self.assertEqual(row.ai_enrichment.profile, {})

    def test_disconnect_while_refreshing_does_not_restore_selection(self):
        # Arrange
        row = ResearcherProfile.objects.create(
            user=self.user, openalex_author_ids=["A123"], authors=[]
        )

        def disconnect(**kwargs):
            self.select(None)
            return PROFILE

        # Act
        with (
            patch.object(OpenAlex, "get_author", return_value=AUTHOR),
            patch.object(
                enrichment_service,
                "run_profile_agent",
                side_effect=disconnect,
            ),
        ):
            refresh_researcher_profile(row.pk)
        # Assert
        self.assertFalse(ResearcherProfile.objects.filter(user=self.user).exists())

    def test_sweep_and_failure_preserve_previous_profile(self):
        # Arrange
        row = ResearcherProfile.objects.create(
            user=self.user, openalex_author_ids=["A123"], authors=[]
        )
        ResearcherProfileEnrichment.objects.filter(pk=row.pk).update(profile=PROFILE)
        # Act
        with patch.object(refresh_researcher_profile, "delay") as queue:
            refresh_due_researcher_profiles()
            with (
                patch.object(OpenAlex, "get_author", side_effect=Timeout),
                self.assertRaises(Timeout),
            ):
                refresh_researcher_profile(row.pk)
            refresh_due_researcher_profiles()
        # Assert
        queue.assert_called_once_with(row.pk)
        row.refresh_from_db()
        self.assertEqual(row.ai_enrichment.profile, PROFILE)
        self.assertGreater(row.ai_enrichment.refresh_at, timezone.now())

    def test_spent_budget_defers_the_build(self):
        # Arrange
        row = ResearcherProfile.objects.create(
            user=self.user, openalex_author_ids=["A123"], authors=[]
        )
        LLMUsageEvent.objects.create(
            user=self.user,
            feature="any",
            tier="default",
            provider="openrouter",
            model="any",
            cost_microusd=10**12,
        )
        # Act
        with (
            patch.object(OpenAlex, "get_author") as lookup,
            patch.object(enrichment_service, "run_profile_agent") as build,
        ):
            refresh_researcher_profile(row.pk)
        # Assert
        lookup.assert_not_called()
        build.assert_not_called()
        row.refresh_from_db()
        self.assertEqual(row.ai_enrichment.profile, {})
        self.assertGreater(row.ai_enrichment.refresh_at, timezone.now())

    def test_build_is_charged_to_the_user_without_a_turn(self):
        # Arrange
        row = ResearcherProfile.objects.create(
            user=self.user, openalex_author_ids=["A123"], authors=[]
        )
        provider = UsageProvider([_text_turn("Nothing found.")])
        # Act
        with (
            patch.object(OpenAlex, "get_author", return_value=AUTHOR),
            patch.object(profile_agent, "resolve_provider", return_value=provider),
        ):
            refresh_researcher_profile(row.pk)
        # Assert
        event = LLMUsageEvent.objects.get()
        self.assertEqual((event.user, event.feature), (self.user, "researcher_profile"))
        self.assertGreater(event.cost_microusd, 0)
        self.assertEqual(budget_status(self.user).turns_used, 0)

    def test_turn_cap_does_not_stop_the_build(self):
        # Arrange: the user has used their only chat turn but has dollars left.
        row = ResearcherProfile.objects.create(
            user=self.user, openalex_author_ids=["A123"], authors=[]
        )
        LLMUsageEvent.objects.create(
            user=self.user,
            feature="notebook_chat",
            tier="default",
            provider="openrouter",
            model="any",
            cost_microusd=1,
        )
        capped = replace(budget_service.resolve_ai_tier(self.user), daily_turn_cap=1)
        provider = UsageProvider([_text_turn("Nothing found.")])
        # Act
        with (
            patch.object(budget_service, "resolve_ai_tier", return_value=capped),
            patch.object(OpenAlex, "get_author", return_value=AUTHOR),
            patch.object(profile_agent, "resolve_provider", return_value=provider),
        ):
            refresh_researcher_profile(row.pk)
        # Assert
        self.assertTrue(
            LLMUsageEvent.objects.filter(feature="researcher_profile").exists()
        )

    def test_refresh_records_the_record_a_selection_was_merged_into(self):
        # Arrange
        row = ResearcherProfile.objects.create(
            user=self.user, openalex_author_ids=["A999"], authors=[]
        )
        # Act
        with (
            # OpenAlex answers the merged-away A999 with the surviving A123.
            patch.object(OpenAlex, "get_author", return_value=AUTHOR),
            patch.object(
                enrichment_service, "run_profile_agent", return_value=PROFILE
            ) as build,
            patch.object(refresh_researcher_profile, "delay") as queue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            refresh_researcher_profile(row.pk)
        # Assert
        self.assertEqual(
            build.call_args.kwargs["selected_authors"][0]["openalex_author_id"], "A123"
        )
        row.refresh_from_db()
        self.assertEqual(row.openalex_author_ids, ["A123"])
        self.assertEqual(row.authors[0]["display_name"], "Lee")
        self.assertEqual(row.ai_enrichment.profile, PROFILE)
        queue.assert_not_called()
