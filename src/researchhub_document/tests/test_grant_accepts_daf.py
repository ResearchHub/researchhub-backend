from rest_framework.test import APITestCase

from note.models import GrantSettings
from note.tests.helpers import create_note
from purchase.models import Grant
from researchhub_document.related_models.constants.document_type import GRANT
from researchhub_document.views.researchhub_post_views import (
    MIN_POST_BODY_LENGTH,
    MIN_POST_TITLE_LENGTH,
)
from user.tests.helpers import create_random_default_user, make_user_verified


class GrantAcceptsDafPublishTests(APITestCase):
    """`grant_accepts_daf` in the publish payload sets `Grant.accepts_daf`."""

    def setUp(self):
        self.author = create_random_default_user("daf_publish_author", moderator=True)
        make_user_verified(self.author)
        self.client.force_authenticate(self.author)

    def _payload(self, **extra):
        return {
            "document_type": "GRANT",
            "created_by": self.author.id,
            "full_src": "body",
            "is_public": True,
            "renderable_text": "x" * MIN_POST_BODY_LENGTH,
            "title": "x" * MIN_POST_TITLE_LENGTH,
            "grant_amount": 50000,
            "grant_currency": "USD",
            "grant_organization": "DAF Foundation",
            "grant_description": "RFP that accepts DAF gifts",
            **extra,
        }

    def test_create_saves_accepts_daf(self):
        # Act
        response = self.client.post(
            "/api/researchhubpost/", self._payload(grant_accepts_daf=True)
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["grant"]["accepts_daf"])
        self.assertTrue(Grant.objects.get(id=response.data["grant"]["id"]).accepts_daf)

    def test_create_defaults_to_off(self):
        # Act
        response = self.client.post("/api/researchhubpost/", self._payload())

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data["grant"]["accepts_daf"])

    def test_create_falls_back_to_draft_setting(self):
        # Arrange
        note, _ = create_note(self.author, organization=None)
        note.document_type = GRANT
        note.save(update_fields=["document_type"])
        GrantSettings.objects.create(note=note, accepts_daf=True)

        # Act
        response = self.client.post(
            "/api/researchhubpost/", self._payload(note_id=note.id)
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["grant"]["accepts_daf"])

    def test_edit_updates_accepts_daf(self):
        # Arrange
        created = self.client.post(
            "/api/researchhubpost/", self._payload(grant_accepts_daf=True)
        )
        grant_id = created.data["grant"]["id"]

        # Act
        updated = self.client.post(
            "/api/researchhubpost/",
            self._payload(post_id=created.data["id"], grant_accepts_daf=False),
        )

        # Assert
        self.assertEqual(updated.status_code, 200)
        self.assertFalse(updated.data["grant"]["accepts_daf"])
        self.assertFalse(Grant.objects.get(id=grant_id).accepts_daf)

    def test_edit_without_field_keeps_value(self):
        # Arrange
        created = self.client.post(
            "/api/researchhubpost/", self._payload(grant_accepts_daf=True)
        )

        # Act
        updated = self.client.post(
            "/api/researchhubpost/", self._payload(post_id=created.data["id"])
        )

        # Assert
        self.assertEqual(updated.status_code, 200)
        self.assertTrue(updated.data["grant"]["accepts_daf"])
