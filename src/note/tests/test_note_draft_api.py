from decimal import Decimal

from django.test import override_settings
from rest_framework.test import APITestCase

from note.models import GrantSettings, Note, NoteContent, PreregistrationSettings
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
from researchhub_document.models import ResearchhubUnifiedDocument
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    NOTE,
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
        self.funder = create_random_authenticated_user("draft_api_funder")
        self.application = create_connected_application()
        self.token = create_api_token(self.user, self.application, "read draft")

    def _create_draft(self, user=None, document_type=GRANT, selected_grant=None):
        return NoteCreationService().create_private_note(
            created_by=user or self.user,
            title="Draft",
            document_type=document_type,
            selected_grant=selected_grant,
        )

    def _rfp(self, status=Grant.OPEN, title="Ocean RFP", **fields):
        """An RFP that another user published."""
        post = create_post(created_by=self.funder, document_type=GRANT, title=title)
        return Grant.objects.create(
            created_by=self.funder,
            unified_document=post.unified_document,
            amount=Decimal(50000),
            status=status,
            **fields,
        )

    def _proposal_draft(self, rfp):
        return self._create_draft(document_type=PREREGISTRATION, selected_grant=rfp)

    def _submit(self, note):
        """Publishes ``note`` as a proposal awaiting moderation; returns its post."""
        post = create_post(created_by=self.user, document_type=PREREGISTRATION)
        post.note = note
        post.save(update_fields=["note"])
        post.unified_document.status = ResearchhubUnifiedDocument.PENDING
        post.unified_document.save(update_fields=["status"])
        return post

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
            "not a draft": self._create_draft(document_type=NOTE),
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

    def test_creates_a_proposal_draft_that_applies_to_an_rfp(self):
        # Arrange
        rfp = self._rfp()
        rfp_post = rfp.unified_document.posts.get()

        # Act
        response = self._call(
            "post",
            URL,
            {"title": "Ocean proposal", "type": "proposal", "rfp_id": rfp.id},
        )

        # Assert
        self.assertEqual(response.status_code, 201)
        note = Note.objects.get(id=response.data["id"])
        self.assertEqual(note.document_type, PREREGISTRATION)
        self.assertEqual(note.selected_grant, rfp)
        self.assertTrue(note.permissions.has_admin_user(self.user))
        self.assertEqual(response.data["type"], "proposal")
        self.assertEqual(
            response.data["applies_to"],
            {
                "id": rfp.id,
                "title": "Ocean RFP",
                "post_id": rfp_post.id,
                "slug": rfp_post.slug,
            },
        )
        self.assertIsNone(response.data["proposal"])

    def test_refuses_a_proposal_draft_without_an_rfp_it_can_apply_to(self):
        cases = {
            "no rfp_id": {"type": "proposal"},
            "unknown RFP": {"type": "proposal", "rfp_id": 999999},
            "closed RFP": {"type": "proposal", "rfp_id": self._rfp(Grant.CLOSED).id},
            "RFP awaiting moderation": {
                "type": "proposal",
                "rfp_id": self._rfp(Grant.PENDING).id,
            },
            "rfp_id on an RFP draft": {"type": "rfp", "rfp_id": self._rfp().id},
        }
        for case, data in cases.items():
            with self.subTest(case):
                # Act
                response = self._call("post", URL, {"title": "Proposal", **data})

                # Assert
                self.assertEqual(response.status_code, 400)
                self.assertIn("rfp_id", response.data)
                self.assertFalse(Note.objects.filter(created_by=self.user).exists())

    def test_a_moderators_token_cannot_apply_to_an_rfp_awaiting_moderation(self):
        """Delegated access never gets the moderator's view of pending RFPs."""
        # Arrange
        moderator = create_random_authenticated_user(
            "draft_api_moderator", moderator=True
        )
        token = create_api_token(moderator, self.application, "read draft")
        pending = self._rfp(Grant.PENDING)

        # Act
        response = self._call(
            "post",
            URL,
            {"title": "Proposal", "type": "proposal", "rfp_id": pending.id},
            token=token,
        )

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertIn("rfp_id", response.data)

    def test_lists_drafts_by_type(self):
        # Arrange
        rfp_draft = self._create_draft()
        proposal_draft = self._create_draft(document_type=PREREGISTRATION)
        cases = {
            # Clients built for RFP drafts don't pass a type.
            "default": ({}, {rfp_draft.id: "rfp"}),
            "rfp": ({"type": "rfp"}, {rfp_draft.id: "rfp"}),
            "proposal": ({"type": "proposal"}, {proposal_draft.id: "proposal"}),
            "all": (
                {"type": "all"},
                {rfp_draft.id: "rfp", proposal_draft.id: "proposal"},
            ),
        }
        for case, (params, expected) in cases.items():
            with self.subTest(case):
                # Act
                response = self._call("get", URL, params)

                # Assert
                self.assertEqual(response.status_code, 200)
                listed = {item["id"]: item["type"] for item in response.data["results"]}
                self.assertEqual(listed, expected)

    def test_rejects_an_unknown_draft_type(self):
        # Act
        response = self._call("get", URL, {"type": "note"})

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertIn("type", response.data)

    def test_edits_and_reads_a_proposal_draft(self):
        # Arrange
        draft = self._create_draft(document_type=PREREGISTRATION)

        # Act
        edited = self._edit(
            draft, None, [{"op": "insert", "at": 0, "blocks": ["Aims", "Methods"]}]
        )
        read = self._call("get", f"{URL}{draft.id}/blocks/")

        # Assert
        self.assertEqual(edited.status_code, 200)
        self.assertEqual(read.status_code, 200)
        self.assertEqual(read.data["block_count"], 2)
        self.assertEqual(read.data["version_id"], edited.data["version_id"])

    def test_links_a_submitted_proposal_draft_to_its_proposal(self):
        # Arrange
        rfp = self._rfp()
        draft = self._create_draft(document_type=PREREGISTRATION, selected_grant=rfp)
        post = self._submit(draft)

        # Act
        listed = self._call("get", URL, {"type": "proposal"})
        edited = self._edit(draft, None, [{"op": "insert", "at": 0, "blocks": ["A"]}])

        # Assert
        self.assertEqual(listed.status_code, 200)
        (item,) = listed.data["results"]
        self.assertTrue(item["published"])
        self.assertEqual(item["applies_to"]["id"], rfp.id)
        self.assertEqual(
            item["proposal"],
            {"post_id": post.id, "slug": post.slug, "status": "PENDING"},
        )
        self.assertIsNone(item["rfp"])
        self.assertEqual(edited.status_code, 409)

    def test_refuses_rfp_details_for_a_proposal_draft(self):
        # Arrange
        draft = self._create_draft(document_type=PREREGISTRATION)

        # Act
        read = self._call("get", f"{URL}{draft.id}/grant_settings/")
        updated = self._call(
            "patch", f"{URL}{draft.id}/grant_settings/", {"organization": "Org"}
        )

        # Assert
        self.assertEqual(read.status_code, 400)
        self.assertIn("proposal draft", read.data["detail"])
        self.assertEqual(updated.status_code, 400)
        self.assertFalse(GrantSettings.objects.filter(note=draft).exists())

    def test_reads_the_proposal_details_with_what_submitting_needs(self):
        # Arrange
        rfp = self._rfp(application_visibility=Grant.APPLICATION_VISIBILITY_OPTIONAL)
        rfp_post = rfp.unified_document.posts.get()
        draft = self._proposal_draft(rfp)

        # Act
        response = self._call("get", f"{URL}{draft.id}/proposal_settings/")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data["applies_to"],
            {
                "id": rfp.id,
                "title": "Ocean RFP",
                "post_id": rfp_post.id,
                "slug": rfp_post.slug,
                "funding_mechanism": Grant.FUNDING,
                "application_visibility": Grant.APPLICATION_VISIBILITY_OPTIONAL,
                "accepts_applications": True,
            },
        )
        self.assertIsNone(response.data["funding_goal"])
        self.assertIsNone(response.data["visibility"])
        self.assertEqual(
            response.data["missing"], ["title", "funding_goal", "cover_image"]
        )
        self.assertTrue(response.data["url"].endswith(f"?note={draft.id}"))

    def test_updates_the_proposal_details(self):
        # Arrange
        rfp = self._rfp()
        other = self._rfp(
            title="Reef RFP",
            application_visibility=Grant.APPLICATION_VISIBILITY_OPTIONAL,
        )
        draft = self._proposal_draft(rfp)
        draft.title = "Coral heat tolerance across reefs"
        draft.save(update_fields=["title"])

        # Act
        response = self._call(
            "patch",
            f"{URL}{draft.id}/proposal_settings/",
            {"rfp_id": other.id, "funding_goal": 25000, "visibility": "Private"},
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["applies_to"]["id"], other.id)
        self.assertEqual(response.data["funding_goal"], "25000.00")
        self.assertEqual(response.data["visibility"], "private")
        self.assertEqual(response.data["missing"], ["cover_image"])
        draft.refresh_from_db()
        self.assertEqual(draft.selected_grant, other)
        settings = PreregistrationSettings.objects.get(note=draft)
        self.assertEqual(settings.goal_amount, Decimal("25000.00"))
        self.assertEqual(settings.goal_currency, "USD")
        self.assertFalse(settings.is_public)

    def test_rejects_proposal_details_that_the_rfp_rules_out(self):
        # Arrange
        award = self._rfp(funding_mechanism=Grant.AWARD)
        private = self._rfp(application_visibility=Grant.APPLICATION_VISIBILITY_PRIVATE)
        public = self._rfp(application_visibility=Grant.APPLICATION_VISIBILITY_PUBLIC)
        cases = {
            "a goal for an award": (award, {"funding_goal": 1000}),
            "a goal when switching to an award": (
                public,
                {"rfp_id": award.id, "funding_goal": 1000},
            ),
            "public for private proposals": (private, {"visibility": "public"}),
            "private for public proposals": (public, {"visibility": "private"}),
            "a closed RFP": (public, {"rfp_id": self._rfp(Grant.CLOSED).id}),
            "an unknown RFP": (public, {"rfp_id": 999999}),
            "a goal of zero": (public, {"funding_goal": 0}),
            "an unknown visibility": (public, {"visibility": "sometimes"}),
            "nothing": (public, {}),
        }
        for case, (rfp, data) in cases.items():
            with self.subTest(case):
                # Arrange
                draft = self._proposal_draft(rfp)

                # Act
                response = self._call(
                    "patch", f"{URL}{draft.id}/proposal_settings/", data
                )

                # Assert
                self.assertEqual(response.status_code, 400)
                self.assertIn("detail", response.data)
                draft.refresh_from_db()
                self.assertEqual(draft.selected_grant, rfp)
                self.assertFalse(
                    PreregistrationSettings.objects.filter(note=draft).exists()
                )

    def test_switching_the_rfp_clears_saved_details_it_rules_out(self):
        optional = Grant.APPLICATION_VISIBILITY_OPTIONAL
        cases = {
            "an award": (
                self._rfp(
                    funding_mechanism=Grant.AWARD, application_visibility=optional
                ),
                None,
                "public",
            ),
            "private proposals": (
                self._rfp(application_visibility=Grant.APPLICATION_VISIBILITY_PRIVATE),
                "25000.00",
                None,
            ),
            "an RFP that allows both": (
                self._rfp(application_visibility=optional),
                "25000.00",
                "public",
            ),
        }
        for case, (rfp, want_goal, want_visibility) in cases.items():
            with self.subTest(case):
                # Arrange
                draft = self._proposal_draft(self._rfp(application_visibility=optional))
                PreregistrationSettings.objects.create(
                    note=draft,
                    goal_amount=Decimal(25000),
                    goal_currency="USD",
                    is_public=True,
                )

                # Act
                response = self._call(
                    "patch", f"{URL}{draft.id}/proposal_settings/", {"rfp_id": rfp.id}
                )

                # Assert
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data["applies_to"]["id"], rfp.id)
                self.assertEqual(response.data["funding_goal"], want_goal)
                self.assertEqual(response.data["visibility"], want_visibility)

    def test_submitted_proposal_details_are_read_only(self):
        # Arrange
        draft = self._proposal_draft(self._rfp())
        self._submit(draft)

        # Act
        read = self._call("get", f"{URL}{draft.id}/proposal_settings/")
        updated = self._call(
            "patch", f"{URL}{draft.id}/proposal_settings/", {"funding_goal": 1000}
        )

        # Assert
        self.assertEqual(read.status_code, 200)
        self.assertTrue(read.data["published"])
        self.assertEqual(read.data["missing"], [])
        # The submitted proposal's own document decides it, not the draft form.
        self.assertEqual(read.data["visibility"], "public")
        self.assertEqual(updated.status_code, 409)
        self.assertFalse(PreregistrationSettings.objects.filter(note=draft).exists())

    def test_refuses_proposal_details_for_an_rfp_draft(self):
        # Arrange
        draft = self._create_draft()

        # Act
        read = self._call("get", f"{URL}{draft.id}/proposal_settings/")
        updated = self._call(
            "patch", f"{URL}{draft.id}/proposal_settings/", {"funding_goal": 1000}
        )

        # Assert
        self.assertEqual(read.status_code, 400)
        self.assertIn("an RFP draft", read.data["detail"])
        self.assertEqual(updated.status_code, 400)
        self.assertFalse(PreregistrationSettings.objects.filter(note=draft).exists())

    def test_needs_edit_permission_to_change_proposal_details(self):
        # Arrange
        draft = self._proposal_draft(self._rfp())
        self._own_permission(draft).update(access_type=VIEWER)

        # Act
        read = self._call("get", f"{URL}{draft.id}/proposal_settings/")
        updated = self._call(
            "patch", f"{URL}{draft.id}/proposal_settings/", {"funding_goal": 1000}
        )

        # Assert
        self.assertEqual(read.status_code, 200)
        self.assertEqual(updated.status_code, 403)
        self.assertFalse(PreregistrationSettings.objects.filter(note=draft).exists())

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
