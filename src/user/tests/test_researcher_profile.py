from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.providers.orcid.provider import OrcidProvider
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TransactionTestCase
from requests import HTTPError, Response, Timeout
from rest_framework.test import APITestCase

from institution.search_service import (
    InstitutionSearchService,
)
from user.models import ResearcherProfile
from user.services.researcher_profile_service import ResearcherProfileService
from utils.openalex import OpenAlex

URL = "/api/user/researcher-profile/"
BASE = "/api/user/openalex/"
SEARCH = BASE + "search/"
ORCID = BASE + "orcid/"
INSTITUTIONS = BASE + "institutions/"
PUBLICATIONS = BASE + "A123/publications/"
AUTHOR = {
    "id": "https://openalex.org/A123",
    "display_name": "Lee",
    "topics": [{"display_name": "Ecology"}],
}


class ResearcherProfileTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="lee@example.org", email="lee@example.org", password="password"
        )
        self.client.force_authenticate(self.user)

    def select(self, *identifiers):
        return self.client.patch(
            URL, {"openalex_author_ids": list(identifiers)}, format="json"
        )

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
        self.assertEqual(self.client.get(URL).data["authors"], [])

    def test_save_is_private_idempotent_and_survives_new_session(self):
        # Arrange
        other = get_user_model().objects.create_user(
            username="other@example.org", email="other@example.org", password="password"
        )
        # Act
        with (
            patch.object(OpenAlex, "get_author", return_value=AUTHOR) as lookup,
        ):
            saved = self.select("A123")
            self.select("A123")
        # Assert
        self.assertEqual(saved.status_code, 200)
        lookup.assert_called_once_with("A123")
        self.client.force_authenticate(other)
        self.assertEqual(self.client.get(URL).data["authors"], [])
        self.select()
        self.client.force_authenticate(self.user)
        self.assertEqual(
            [a["openalex_author_id"] for a in self.client.get(URL).data["authors"]],
            ["A123"],
        )
        self.assertEqual(self.user.author_profile.openalex_ids, [])
        self.assertEqual(self.select().data, {"authors": []})
        self.assertFalse(ResearcherProfile.objects.exists())

    def test_append_preserves_a_record_linked_during_lookup(self):
        # Arrange
        def resolve(identifier):
            ResearcherProfile.objects.create(
                user=self.user, openalex_author_ids=["A123"], authors=[AUTHOR]
            )
            return {**AUTHOR, "id": identifier}

        # Act
        with patch.object(OpenAlex, "get_author", side_effect=resolve):
            response = self.client.patch(
                URL, {"mode": "append", "openalex_author_ids": ["A456"]}, format="json"
            )
        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            ResearcherProfile.selected_author_ids(self.user.pk), ["A123", "A456"]
        )
        self.assertEqual(response.data["authors"][0], AUTHOR)

    def test_stale_replacement_and_disconnect_do_not_drop_links(self):
        # Arrange
        row = ResearcherProfile.objects.create(
            user=self.user, openalex_author_ids=["A123"], authors=[AUTHOR]
        )
        # Act
        with patch.object(
            OpenAlex, "get_author", return_value={**AUTHOR, "id": "A456"}
        ):
            results = [
                self.client.patch(
                    URL, {"openalex_author_ids": ids, "expected_ids": []}, format="json"
                )
                for ids in ([], ["A456"])
            ]
        # Assert
        self.assertEqual([r.status_code for r in results], [409, 409])
        row.refresh_from_db()
        self.assertEqual(row.openalex_author_ids, ["A123"])

    def test_append_limit_is_checked_after_merges_without_resetting_profile(self):
        # Arrange
        ids = [f"A{i}" for i in range(10)]
        row = ResearcherProfile.objects.create(
            user=self.user,
            openalex_author_ids=ids,
            authors=[{**AUTHOR, "id": i} for i in ids],
        )
        updated = row.updated_date

        # Act
        with patch.object(
            OpenAlex, "get_author", side_effect=[{**AUTHOR, "id": "A2"}, AUTHOR]
        ):
            results = [
                self.client.patch(
                    URL,
                    {"mode": "append", "openalex_author_ids": ["A99"]},
                    format="json",
                )
                for _ in range(2)
            ]

        # Assert
        self.assertEqual([r.status_code for r in results], [200, 400])
        row.refresh_from_db()
        self.assertEqual(row.openalex_author_ids, ids)
        self.assertEqual(row.updated_date, updated)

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
        self.assertFalse(ResearcherProfile.objects.exists())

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
        key = "user:recent-publications:A123"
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
        ResearcherProfile.objects.create(
            user=self.user, openalex_author_ids=["A123"], authors=[AUTHOR]
        )
        missing = Response()
        missing.status_code = 404
        # Act & Assert
        with patch.object(OpenAlex, "get_author") as lookup:
            self.assertEqual(self.select("badA123").status_code, 400)
            self.assertEqual(
                self.select(*[f"A{n}" for n in range(11)]).status_code, 400
            )
            lookup.assert_not_called()
            lookup.side_effect = HTTPError(response=missing)
            self.assertEqual(self.select("A123", "A456").status_code, 400)
            lookup.side_effect = Timeout
            self.assertEqual(self.select("A456").status_code, 503)
        self.assertEqual(self.client.get(URL).data["authors"], [AUTHOR])

    def test_several_records_keep_order_and_merged_ids_resolve(self):
        # Arrange
        records = {
            "A123": AUTHOR,
            "A456": {**AUTHOR, "id": "https://openalex.org/A456"},
            # OpenAlex answers an ID it merged away with the surviving record.
            "A789": AUTHOR,
        }
        # Act
        with patch.object(OpenAlex, "get_author", side_effect=records.get):
            saved = self.select("A456", "A123", "A456", "A789")
        # Assert
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(
            [a["openalex_author_id"] for a in saved.data["authors"]], ["A456", "A123"]
        )
        self.assertEqual(
            ResearcherProfile.selected_author_ids(self.user.pk), ["A456", "A123"]
        )


class ConcurrentResearcherProfileTests(TransactionTestCase):
    def test_two_suggestions_can_link_the_first_records_together(self):
        # Arrange
        user = get_user_model().objects.create_user(
            username="links@example.org", email="links@example.org", password="password"
        )
        ready = Barrier(2, timeout=10)

        def resolve(identifier):
            ready.wait()
            return {**AUTHOR, "id": identifier}

        def append(identifier):
            try:
                return ResearcherProfileService().select(
                    user, [identifier], append=True
                )
            finally:
                connection.close()

        # Act
        with (
            patch.object(OpenAlex, "get_author", side_effect=resolve),
            patch("research_ai.signals.refresh_researcher_profile.delay"),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            results = list(pool.map(append, ["A123", "A456"]))

        # Assert
        self.assertEqual(sorted(map(len, results)), [1, 2])
        self.assertCountEqual(
            ResearcherProfile.selected_author_ids(user.pk), ["A123", "A456"]
        )
