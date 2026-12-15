from unittest.mock import Mock, patch

from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.providers.orcid.provider import OrcidProvider
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils import timezone
from requests import HTTPError, Response, Timeout
from rest_framework.test import APITestCase

from research_ai.models import AssistantProfile, Expert
from research_ai.services.assistant_profile_service import AssistantProfileService
from research_ai.services.notebook_chat.researcher_profile_tools import (
    ResearcherProfileToolset,
)
from research_ai.services.recruiting_chat.institution_search import (
    InstitutionSearchService,
)
from research_ai.services.user_profile_tools import UserProfileToolset
from research_ai.tasks import refresh_assistant_profile, refresh_due_assistant_profiles
from utils.openalex import OpenAlex

URL = "/api/research_ai/assistant/profile/"
BASE = "/api/research_ai/assistant/openalex/"
SEARCH = BASE + "search/"
ORCID = BASE + "orcid/"
INSTITUTIONS = BASE + "institutions/"
PUBLICATIONS = BASE + "A123/publications/"
AUTHOR = {
    "id": "https://openalex.org/A123",
    "display_name": "Lee",
    "topics": [{"display_name": "Ecology"}],
}
PROFILE = {
    "resolution": {"openalex_author_id": "A123"},
    "works": [{"title": "Paper"}],
    "capabilities": [{"name": "Imaging"}],
}


class AssistantProfileTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="lee@example.org", email="lee@example.org", password="password"
        )
        self.client.force_authenticate(self.user)

    def select(self, identifier):
        return self.client.patch(URL, {"openalex_author_id": identifier}, format="json")

    def test_requires_authentication(self):
        # Arrange
        self.client.force_authenticate(None)
        # Act & Assert
        for response in (
            self.client.get(URL),
            self.client.get(ORCID),
            self.client.get(INSTITUTIONS, {"q": "Columbia"}),
            self.client.get(PUBLICATIONS),
            self.client.get(SEARCH, {"q": "Lee"}),
            self.select("A123"),
        ):
            self.assertIn(response.status_code, (401, 403))

    def test_search_prioritizes_existing_author_and_does_not_select(self):
        # Arrange
        author = self.user.author_profile
        author.openalex_ids = ["A123"]
        author.save(update_fields=["openalex_ids"])
        other = {**AUTHOR, "id": "A456"}
        # Act
        with patch.object(
            OpenAlex,
            "search_authors_via_name",
            return_value={"results": [other, AUTHOR]},
        ):
            response = self.client.get(SEARCH, {"q": "Lee"})
        # Assert
        first = response.data["results"][0]
        self.assertEqual(first["openalex_author_id"], "A123")
        self.assertEqual(first["top_topics"], ["Ecology"])
        self.assertIsNone(self.client.get(URL).data["author"])

    def test_save_is_private_idempotent_and_survives_new_session(self):
        # Arrange
        other = get_user_model().objects.create_user(
            username="other@example.org", email="other@example.org", password="password"
        )
        # Act
        with (
            patch.object(OpenAlex, "get_author", return_value=AUTHOR) as lookup,
            patch.object(refresh_assistant_profile, "delay") as queue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            saved = self.select("A123")
            self.select("A123")
        # Assert
        self.assertEqual(saved.status_code, 200)
        lookup.assert_called_once_with("A123")
        queue.assert_called_once_with(AssistantProfile.objects.get(user=self.user).pk)
        self.client.force_authenticate(other)
        self.assertIsNone(self.client.get(URL).data["author"])
        self.select(None)
        self.client.force_authenticate(self.user)
        self.assertEqual(
            self.client.get(URL).data["author"]["openalex_author_id"], "A123"
        )
        self.assertEqual(self.user.author_profile.openalex_ids, [])
        self.assertEqual(self.select(None).data, {"author": None})
        self.assertFalse(AssistantProfile.objects.exists())

    def test_direct_id_lookup_is_normalized_and_uses_latest_affiliation(self):
        # Arrange
        record = {**AUTHOR, "last_known_institutions": [{"display_name": "Institute"}]}
        # Act
        with patch.object(OpenAlex, "get_author", return_value=record) as lookup:
            response = self.client.get(SEARCH, {"q": "https://openalex.org/a123/"})
        # Assert
        lookup.assert_called_once_with("A123")
        self.assertEqual(response.data["results"][0]["institutions"], ["Institute"])

    def test_institution_lookup_and_paginated_search(self):
        # Arrange
        institution = {"id": "I456", "name": "Columbia University"}
        result = {"meta": {"count": 11, "per_page": 10}, "results": [AUTHOR]}
        params = {"q": "Lee", "institution_id": institution["id"]}
        # Act
        with (
            patch.object(
                InstitutionSearchService, "search", return_value=[institution]
            ),
            patch.object(
                OpenAlex, "search_authors_via_name", return_value=result
            ) as lookup,
        ):
            suggestions = self.client.get(INSTITUTIONS, {"q": "Columbia"})
            first = self.client.get(SEARCH, params)
            last = self.client.get(SEARCH, {**params, "page": 2})
        # Assert
        self.assertEqual(suggestions.data["results"], [institution])
        lookup.assert_called_with("Lee", page=2, institution_id="I456")
        self.assertTrue(first.data["has_more"])
        self.assertFalse(last.data["has_more"])

    def test_invalid_filters_never_reach_openalex(self):
        # Arrange
        params = ({"page": 0}, {"page": 1001}, {"institution_id": "I4|I5"})
        # Act & Assert
        with patch.object(OpenAlex, "_get") as lookup:
            for options in params:
                response = self.client.get(SEARCH, {"q": "Lee", **options})
                self.assertEqual(response.status_code, 400)
            response = self.client.get(BASE + "W5/publications/")
            self.assertEqual(response.status_code, 400)
            lookup.assert_not_called()

    def test_orcid_uses_only_account_connection_and_never_auto_saves(self):
        # Arrange
        orcid = "0000-0002-1825-0097"
        record = {**AUTHOR, "orcid": f"https://orcid.org/{orcid}"}
        # Act
        with patch.object(
            OpenAlex, "get_author_via_orcid", return_value=record
        ) as lookup:
            before = self.client.get(ORCID, {"orcid": orcid})
            SocialAccount.objects.create(
                user=self.user, uid=orcid, provider=OrcidProvider.id
            )
            after = self.client.get(ORCID, {"orcid": "0000-0000-0000-0001"})
        # Assert
        lookup.assert_called_once_with(orcid)
        self.assertIsNone(before.data["author"])
        self.assertEqual(after.data["author"]["openalex_author_id"], "A123")
        self.assertFalse(AssistantProfile.objects.exists())

    def test_inconsistent_orcid_is_not_suggested(self):
        # Arrange
        SocialAccount.objects.create(
            user=self.user, uid="0000-0002-1825-0097", provider=OrcidProvider.id
        )
        # Act
        with patch.object(
            OpenAlex,
            "get_author_via_orcid",
            return_value={**AUTHOR, "orcid": "0000-0000-0000-0001"},
        ):
            response = self.client.get(ORCID)
        # Assert
        self.assertIsNone(response.data["author"])

    def test_publications_are_recent_bounded_and_cached_by_author(self):
        # Arrange
        key = "assistant:recent-publications:A123"
        cache.delete(key)
        self.addCleanup(cache.delete, key)
        works = [{"display_name": f"Paper {n}"} for n in range(4)]
        # Act
        with patch.object(OpenAlex, "get_works", return_value=(works, None)) as lookup:
            result = self.client.get(PUBLICATIONS)
            again = self.client.get(PUBLICATIONS)
        # Assert
        lookup.assert_called_once_with(
            openalex_author_id="A123", batch_size=3, sort="publication_date:desc"
        )
        self.assertEqual(result.data, {"titles": ["Paper 0", "Paper 1", "Paper 2"]})
        self.assertEqual(again.data, result.data)

    def test_lookup_misses_and_service_outages_are_distinct(self):
        # Arrange
        missing = Response()
        missing.status_code = 404
        # Act
        with patch.object(
            OpenAlex, "get_author", side_effect=HTTPError(response=missing)
        ):
            result = self.client.get(SEARCH, {"q": "A123"})
        with patch.object(OpenAlex, "search_authors_via_name", side_effect=Timeout):
            unavailable = self.client.get(SEARCH, {"q": "Lee"})
        # Assert
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.data, {"results": [], "has_more": False})
        self.assertEqual(unavailable.status_code, 503)

    def test_invalid_change_preserves_choice(self):
        # Arrange
        AssistantProfile.objects.create(
            user=self.user, openalex_author_id="A123", author=AUTHOR
        )
        # Act & Assert
        with patch.object(OpenAlex, "get_author", return_value=AUTHOR) as lookup:
            self.assertEqual(self.select("badA123").status_code, 400)
            lookup.assert_not_called()
            self.assertEqual(self.select("A456").status_code, 400)
            lookup.side_effect = Timeout
            self.assertEqual(self.select("A456").status_code, 503)
        self.assertEqual(self.client.get(URL).data["author"], AUTHOR)

    def test_refresh_is_claimed_once_and_exposed_instead_of_expert(self):
        # Arrange
        Expert.objects.create(
            email=self.user.email,
            registered_user=self.user,
            profile={"works": [{"title": "Wrong"}]},
        )
        row = AssistantProfile.objects.create(
            user=self.user, openalex_author_id="A123", author={}
        )
        tool = ResearcherProfileToolset(
            user=self.user, selected_author_id="A123"
        ).build_tools()[0]
        public = UserProfileToolset(
            user=self.user, selected_author_id="A123"
        ).build_tools()[0]
        self.assertEqual(tool.handler({})["profile"]["works"], [])
        self.assertEqual(public.handler({})["identifiers"]["openalex"], [AUTHOR["id"]])
        # Act
        with (
            patch.object(OpenAlex, "get_author", return_value=AUTHOR),
            patch(
                "research_ai.services.assistant_profile_service.run_profile_agent",
                return_value=PROFILE,
            ) as build,
        ):
            refresh_assistant_profile(row.pk)
            refresh_assistant_profile(row.pk)
        # Assert
        build.assert_called_once()
        row.refresh_from_db()
        self.assertGreater(row.refresh_at, timezone.now())
        result = tool.handler({})["profile"]
        self.assertEqual(result["works"], PROFILE["works"])
        self.assertEqual(result["capabilities"], PROFILE["capabilities"])
        self.assertEqual(result["resolution"]["top_topics"], ["Ecology"])

    def test_old_build_cannot_overwrite_replacement(self):
        # Arrange
        row = AssistantProfile.objects.create(
            user=self.user, openalex_author_id="A123", author={}
        )
        client = Mock()
        client.get_author.side_effect = [AUTHOR, {**AUTHOR, "id": "A456"}]
        service = AssistantProfileService(client)

        def replace(*args, **kwargs):
            service.select(self.user, "A456")
            return PROFILE

        # Act
        with patch(
            "research_ai.services.assistant_profile_service.run_profile_agent",
            side_effect=replace,
        ):
            service.refresh(row.pk)
        # Assert
        row.refresh_from_db()
        self.assertEqual(row.openalex_author_id, "A456")
        self.assertEqual(row.profile, {})

    def test_disconnect_while_refreshing_does_not_restore_selection(self):
        # Arrange
        row = AssistantProfile.objects.create(
            user=self.user, openalex_author_id="A123", author={}
        )

        def disconnect(**kwargs):
            self.select(None)
            return PROFILE

        # Act
        with (
            patch.object(OpenAlex, "get_author", return_value=AUTHOR),
            patch(
                "research_ai.services.assistant_profile_service.run_profile_agent",
                side_effect=disconnect,
            ),
        ):
            refresh_assistant_profile(row.pk)
        # Assert
        self.assertFalse(AssistantProfile.objects.filter(user=self.user).exists())

    def test_sweep_and_failure_preserve_previous_profile(self):
        # Arrange
        row = AssistantProfile.objects.create(
            user=self.user, openalex_author_id="A123", author={}, profile=PROFILE
        )
        # Act
        with patch.object(refresh_assistant_profile, "delay") as queue:
            refresh_due_assistant_profiles()
            with (
                patch.object(OpenAlex, "get_author", side_effect=Timeout),
                self.assertRaises(Timeout),
            ):
                refresh_assistant_profile(row.pk)
            refresh_due_assistant_profiles()
        # Assert
        queue.assert_called_once_with(row.pk)
        row.refresh_from_db()
        self.assertEqual(row.profile, PROFILE)
        self.assertGreater(row.refresh_at, timezone.now())
