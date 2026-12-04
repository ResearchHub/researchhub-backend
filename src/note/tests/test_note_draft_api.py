from decimal import Decimal

from django.test import override_settings
from rest_framework.test import APITestCase

from note.models import GrantSettings, Note, NoteContent
from note.services.note_creation_service import NoteCreationService
from oauth.tests.helpers import (
    API_RESOURCE,
    MCP_RESOURCE,
    create_api_token,
    create_connected_application,
)
from purchase.models import Grant
from researchhub_access_group.constants import VIEWER
from researchhub_access_group.models import Permission
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
)
from user.tests.helpers import create_random_authenticated_user

URL = "/api/note_draft/"


@override_settings(
    OAUTH_ENABLED=True,
    OAUTH_MCP_RESOURCE=MCP_RESOURCE,
    OAUTH_API_RESOURCE=API_RESOURCE,
    BASE_FRONTEND_URL="https://researchhub.example.com",
)
class NoteDraftApiTests(APITestCase):
    def setUp(self):
        self.user = create_random_authenticated_user("draft_api_user")
        self.application = create_connected_application()
        self.token = create_api_token(self.user, self.application, "read draft")

    def _create_draft(self, user=None, document_type=GRANT):
        return NoteCreationService().create_private_note(
            created_by=user or self.user,
            title="Draft",
            document_type=document_type,
        )

    def _own_permission(self, note):
        """The creator's permission on a private draft (the org has NO_ACCESS)."""
        return Permission.objects.filter(
            object_id=note.unified_document_id,
            user=self.user,
            organization__isnull=True,
        )

    def _call(self, method, url, data=None, token=None):
        token = token or self.token
        return getattr(self.client, method)(
            url, data, HTTP_AUTHORIZATION=f"Bearer {token.token}"
        )

    def _edit(self, note, expected_version_id, edits):
        return self._call(
            "post",
            f"{URL}{note.id}/edits/",
            {"expected_version_id": expected_version_id, "edits": edits},
        )

    def _publish(self, note, status=Grant.PENDING):
        """Publishes ``note`` as an RFP awaiting moderation; returns the RFP."""
        post = create_post(created_by=self.user, document_type=GRANT)
        post.note = note
        post.save(update_fields=["note"])
        return Grant.objects.create(
            created_by=self.user,
            unified_document=post.unified_document,
            amount=Decimal(50000),
            status=status,
        )

    def test_creates_a_private_rfp_draft(self):
        # Act
        response = self._call("post", URL, {"title": "  Climate   RFP "})

        # Assert
        self.assertEqual(response.status_code, 201)
        note = Note.objects.get(id=response.data["id"])
        self.assertEqual(note.title, "Climate RFP")
        self.assertEqual(note.document_type, GRANT)
        self.assertEqual(note.created_by, self.user)
        self.assertTrue(note.permissions.has_admin_user(self.user))
        self.assertEqual(response.data["title"], "Climate RFP")
        self.assertFalse(response.data["published"])
        self.assertEqual(
            response.data["url"],
            f"https://researchhub.example.com/workspace?note={note.id}",
        )

    def test_rejects_a_blank_title(self):
        # Act
        response = self._call("post", URL, {"title": "   "})

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertIn("title", response.data)
        self.assertFalse(Note.objects.filter(created_by=self.user).exists())

    def test_reaches_only_the_users_accessible_drafts(self):
        # Arrange
        draft = self._create_draft()
        removed = self._create_draft()
        removed.unified_document.is_removed = True
        removed.unified_document.save(update_fields=["is_removed"])
        inaccessible = self._create_draft()
        self._own_permission(inaccessible).delete()
        out_of_reach = {
            "no longer accessible": inaccessible,
            "another user's": self._create_draft(
                user=create_random_authenticated_user("other_draft_user")
            ),
            "not an RFP": self._create_draft(document_type=PREREGISTRATION),
            "removed": removed,
        }

        # Act
        listed = self._call("get", URL)

        # Assert
        self.assertEqual(listed.status_code, 200)
        self.assertEqual([item["id"] for item in listed.data["results"]], [draft.id])
        for case, note in out_of_reach.items():
            with self.subTest(case):
                response = self._call("get", f"{URL}{note.id}/blocks/")
                self.assertEqual(response.status_code, 404)

    def test_links_a_published_draft_to_its_rfp(self):
        # Arrange
        unpublished = self._create_draft()
        published = self._create_draft()
        rfp = self._publish(published, status=Grant.OPEN)
        expected = {
            "id": rfp.id,
            "status": "OPEN",
            "post_id": published.post.id,
            "slug": published.post.slug,
        }

        # Act
        listed = self._call("get", URL)
        details = self._call("get", f"{URL}{published.id}/grant_settings/")
        unpublished_details = self._call(
            "get", f"{URL}{unpublished.id}/grant_settings/"
        )
        read = self._call("get", f"{URL}{published.id}/blocks/")
        unpublished_read = self._call("get", f"{URL}{unpublished.id}/blocks/")

        # Assert
        self.assertEqual(listed.status_code, 200)
        rfps = {item["id"]: item["rfp"] for item in listed.data["results"]}
        self.assertEqual(rfps, {published.id: expected, unpublished.id: None})
        self.assertEqual(details.status_code, 200)
        self.assertEqual(details.data["rfp"], expected)
        self.assertIsNone(unpublished_details.data["rfp"])
        self.assertEqual(read.status_code, 200)
        self.assertEqual(read.data["rfp"], expected)
        self.assertIsNone(unpublished_read.data["rfp"])

    def test_edits_and_reads_the_body(self):
        # Arrange
        draft = self._create_draft()

        # Act
        edited = self._edit(
            draft, None, [{"op": "insert", "at": 0, "blocks": ["Scope", "Budget"]}]
        )
        read = self._call("get", f"{URL}{draft.id}/blocks/")

        # Assert
        self.assertEqual(edited.status_code, 200)
        self.assertEqual(edited.data["block_count"], 2)
        version = NoteContent.objects.get(id=edited.data["version_id"])
        self.assertEqual(version.created_via, NoteContent.CREATED_VIA_MCP)
        self.assertEqual(version.created_by, self.user)
        self.assertEqual(read.status_code, 200)
        self.assertEqual(read.data["version_id"], version.id)
        self.assertEqual(read.data["block_count"], 2)
        self.assertFalse(read.data["published"])
        self.assertTrue(read.data["url"].endswith(f"?note={draft.id}"))

    def test_rejects_a_stale_edit_with_the_current_draft(self):
        # Arrange
        draft = self._create_draft()
        first = self._edit(draft, None, [{"op": "insert", "at": 0, "blocks": ["A"]}])

        # Act
        response = self._edit(draft, None, [{"op": "insert", "at": 0, "blocks": ["B"]}])

        # Assert
        self.assertEqual(response.status_code, 409)
        self.assertIn("nothing was saved", response.data["detail"])
        self.assertEqual(
            response.data["current"]["version_id"], first.data["version_id"]
        )
        self.assertEqual(NoteContent.objects.filter(note=draft).count(), 1)

    def test_rejects_invalid_edits(self):
        # Arrange
        draft = self._create_draft()

        # Act
        response = self._edit(draft, None, [{"op": "rewrite"}])

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertIn("detail", response.data)
        self.assertFalse(NoteContent.objects.filter(note=draft).exists())

    def test_requires_a_version_to_continue_a_read(self):
        # Arrange
        draft = self._create_draft()

        # Act
        response = self._call("get", f"{URL}{draft.id}/blocks/", {"start_block": 1})

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertIn("version_id is required", response.data["detail"])

    def test_renames_a_draft(self):
        # Arrange
        draft = self._create_draft()

        # Act
        response = self._call("patch", f"{URL}{draft.id}/", {"title": "Ocean RFP"})

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["title"], "Ocean RFP")
        draft.refresh_from_db()
        self.assertEqual(draft.title, "Ocean RFP")

    def test_published_drafts_are_read_only(self):
        # Arrange
        draft = self._create_draft()
        self._publish(draft)

        # Act
        read = self._call("get", f"{URL}{draft.id}/blocks/")
        edited = self._edit(draft, None, [{"op": "insert", "at": 0, "blocks": ["A"]}])
        renamed = self._call("patch", f"{URL}{draft.id}/", {"title": "Renamed"})
        detailed = self._call(
            "patch", f"{URL}{draft.id}/grant_settings/", {"organization": "Org"}
        )

        # Assert
        self.assertEqual(read.status_code, 200)
        self.assertTrue(read.data["published"])
        self.assertEqual(edited.status_code, 409)
        self.assertEqual(renamed.status_code, 409)
        self.assertEqual(detailed.status_code, 409)
        draft.refresh_from_db()
        self.assertEqual(draft.title, "Draft")
        self.assertFalse(NoteContent.objects.filter(note=draft).exists())
        self.assertFalse(GrantSettings.objects.filter(note=draft).exists())

    def test_needs_edit_permission_to_change_a_draft(self):
        # Arrange
        draft = self._create_draft()
        self._own_permission(draft).update(access_type=VIEWER)

        # Act
        read = self._call("get", f"{URL}{draft.id}/blocks/")
        edited = self._edit(draft, None, [{"op": "insert", "at": 0, "blocks": ["A"]}])
        renamed = self._call("patch", f"{URL}{draft.id}/", {"title": "Renamed"})
        detailed = self._call(
            "patch", f"{URL}{draft.id}/grant_settings/", {"organization": "Org"}
        )

        # Assert
        self.assertEqual(read.status_code, 200)
        self.assertEqual(edited.status_code, 403)
        self.assertEqual(renamed.status_code, 403)
        self.assertEqual(detailed.status_code, 403)
        self.assertFalse(NoteContent.objects.filter(note=draft).exists())
        self.assertFalse(GrantSettings.objects.filter(note=draft).exists())

    def test_reads_the_details_with_what_publishing_needs(self):
        # Arrange
        draft = self._create_draft()

        # Act
        response = self._call("get", f"{URL}{draft.id}/grant_settings/")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data["missing"],
            ["amount", "description", "contact_user_ids", "cover_image"],
        )
        self.assertEqual(response.data["current_user"]["user_id"], self.user.id)
        self.assertTrue(response.data["url"].endswith(f"?note={draft.id}"))

    def test_updates_the_details(self):
        # Arrange
        draft = self._create_draft()

        # Act
        response = self._call(
            "patch",
            f"{URL}{draft.id}/grant_settings/",
            {
                "amount": 50000,
                "description": "Funding for open climate models.",
                "contact_user_ids": [self.user.id],
            },
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["amount"], "50000.00")
        self.assertEqual(response.data["missing"], ["cover_image"])
        settings = GrantSettings.objects.get(note=draft)
        self.assertEqual(settings.description, "Funding for open climate models.")
        self.assertEqual(list(settings.contacts.all()), [self.user])

    def test_rejects_invalid_details(self):
        # Arrange
        draft = self._create_draft()

        # Act
        response = self._call(
            "patch",
            f"{URL}{draft.id}/grant_settings/",
            {"application_visibility": "SOMETIMES"},
        )

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertIn("application_visibility", response.data["detail"])
        self.assertFalse(GrantSettings.objects.filter(note=draft).exists())

    def test_requires_the_draft_scope(self):
        # Arrange
        token = create_api_token(self.user, self.application, "read")

        # Act
        response = self._call("get", URL, token=token)

        # Assert
        self.assertEqual(response.status_code, 403)

    def test_refuses_a_revoked_connection(self):
        # Arrange
        self.token.delegation.source_token.delete()

        # Act
        response = self._call("get", URL)

        # Assert
        self.assertEqual(response.status_code, 401)

    def test_refuses_the_web_apps_token(self):
        # Act
        response = self.client.get(
            URL, HTTP_AUTHORIZATION=f"Token {self.user.auth_token.key}"
        )

        # Assert
        self.assertEqual(response.status_code, 401)
