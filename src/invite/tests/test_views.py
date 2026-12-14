import uuid

from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from invite.related_models.note_invitation import NoteInvitation
from invite.related_models.organization_invitation import OrganizationInvitation
from note.tests.helpers import create_note
from researchhub_access_group.constants import ADMIN, EDITOR, MEMBER
from user.constants.gatekeeper_constants import ELN


class OrganizationInvitationViewsTest(APITestCase):
    def setUp(self):
        # Create + auth user
        self.sender = get_user_model().objects.create_user(
            username="user1@researchhub.com",
            password=uuid.uuid4().hex,
            email="user1@researchhub.com",
        )
        self.recipient = get_user_model().objects.create_user(
            username="user2@researchhub.com",
            password=uuid.uuid4().hex,
            email="user2@researchhub.com",
        )

        # Create org
        self.client.force_authenticate(self.sender)
        response = self.client.post("/api/organization/", {"name": "ORG A"})
        self.org = response.data

    def test_list_invites_sender(self):
        response = OrganizationInvitation.create(
            expiration_time=1440,
            recipient=self.recipient,
            inviter_id=self.sender.id,
            organization_id=self.org["id"],
        )

        # Get org invite as sender
        response = self.client.get("/api/invite/organization/")
        self.assertEqual(response.status_code, 200)

        self.assertEqual(len(response.data["results"]), 0)

    def test_list_invites_receiver(self):
        response = OrganizationInvitation.create(
            expiration_time=1440,
            recipient=self.recipient,
            inviter_id=self.sender.id,
            organization_id=self.org["id"],
        )

        # Get org invite as recipient
        self.client.force_authenticate(self.recipient)
        response = self.client.get("/api/invite/organization/")
        self.assertEqual(response.status_code, 200)

        self.assertEqual(len(response.data["results"]), 1)

    def test_invites_cannot_be_created_or_changed_directly(self):
        # Arrange
        invite = OrganizationInvitation.create(
            recipient=self.recipient,
            recipient_email=self.recipient.email,
            inviter=self.sender,
            organization_id=self.org["id"],
            invite_type=MEMBER,
        )
        self.client.force_authenticate(self.recipient)
        payload = {
            "organization": self.org["id"],
            "invite_type": ADMIN,
            "inviter": self.recipient.id,
            "key": "custom-key",
            "recipient_email": self.recipient.email,
            "expiration_date": "2100-01-01T00:00:00Z",
        }
        detail_url = f"/api/invite/organization/{invite.id}/"

        # Act
        created = self.client.post("/api/invite/organization/", payload)
        replaced = self.client.put(detail_url, payload)
        updated = self.client.patch(detail_url, {"invite_type": ADMIN})
        deleted = self.client.delete(detail_url)

        # Assert
        self.assertEqual(created.status_code, 405)
        for response in (replaced, updated, deleted):
            self.assertEqual(response.status_code, 404)

        saved = OrganizationInvitation.objects.get()
        self.assertEqual(saved.key, invite.key)
        self.assertEqual(saved.invite_type, MEMBER)

    def test_admin_invite_can_be_accepted(self):
        # Arrange
        self.client.post(
            f"/api/organization/{self.org['id']}/invite_user/",
            {"email": self.recipient.email, "access_type": MEMBER},
        )
        invite = OrganizationInvitation.objects.get(recipient=self.recipient)
        self.client.force_authenticate(self.recipient)

        # Act
        response = self.client.post(
            f"/api/invite/organization/{invite.key}/accept_invite/"
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        permission = invite.organization.permissions.get(user=self.recipient)
        self.assertEqual(permission.access_type, MEMBER)


class NoteInvitationViewsTest(APITestCase):
    def setUp(self):
        # Create + auth user
        self.sender = get_user_model().objects.create_user(
            username="user1@researchhub_test.com",
            password=uuid.uuid4().hex,
            email="user1@researchhub_test.com",
        )
        self.recipient = get_user_model().objects.create_user(
            username="user2@researchhub_test.com",
            password=uuid.uuid4().hex,
            email="user2@researchhub_test.com",
        )

        # Create note
        self.client.force_authenticate(self.sender)
        response = self.client.post("/api/note/", {"name": "NOTE A"})
        self.org = response.data

    def test_list_invites_sender(self):
        response = NoteInvitation.create(
            expiration_time=1440,
            recipient=self.recipient,
            inviter_id=self.sender.id,
            note_id=self.org["id"],
        )

        # Get note invite as sender
        response = self.client.get("/api/invite/note/")
        self.assertEqual(response.status_code, 200)

        self.assertEqual(len(response.data["results"]), 0)

    def test_list_invites_receiver(self):
        response = NoteInvitation.create(
            expiration_time=1440,
            recipient=self.recipient,
            inviter_id=self.sender.id,
            note_id=self.org["id"],
        )

        # Get note invite as recipient
        self.client.force_authenticate(self.recipient)
        response = self.client.get("/api/invite/note/")
        self.assertEqual(response.status_code, 200)

        self.assertEqual(len(response.data["results"]), 1)


class NoteInvitationAcceptViewsTest(APITestCase):
    def setUp(self):
        self.sender = get_user_model().objects.create_user(
            username="sender@researchhub.com",
            password=uuid.uuid4().hex,
            email="sender@researchhub.com",
        )
        self.note, _ = create_note(self.sender, None, title="Test note")

    def test_accept_invite_claims_recipientless_invite(self):
        # Arrange
        recipient_email = "invited@researchhub.com"
        invite = NoteInvitation.create(
            expiration_time=1440,
            recipient=None,
            recipient_email=recipient_email,
            inviter_id=self.sender.id,
            note_id=self.note.id,
            invite_type=EDITOR,
        )
        new_recipient = get_user_model().objects.create_user(
            username="signup@researchhub.com",
            password=uuid.uuid4().hex,
            email="signup@researchhub.com",
        )
        self.client.force_authenticate(user=new_recipient)

        # Act
        response = self.client.post(f"/api/invite/note/{invite.key}/accept_invite/")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"], "User has accepted invitation")
        self.assertEqual(response.data["note_id"], self.note.id)

        invite.refresh_from_db()
        self.assertTrue(invite.accepted)
        self.assertEqual(invite.recipient, new_recipient)

        permission = self.note.unified_document.permissions.get(user=new_recipient)
        self.assertEqual(permission.access_type, EDITOR)

        response = self.client.get(
            "/api/gatekeeper/check_current_user/",
            {"type": ELN},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.data, True)

    def test_accept_invite_requires_authentication(self):
        # Arrange
        invite = NoteInvitation.create(
            expiration_time=1440,
            recipient=None,
            recipient_email="new-recipient@researchhub.com",
            inviter_id=self.sender.id,
            note_id=self.note.id,
        )
        self.client.force_authenticate(user=None)

        # Act
        response = self.client.post(f"/api/invite/note/{invite.key}/accept_invite/")

        # Assert
        self.assertEqual(response.status_code, 401)

        invite.refresh_from_db()
        self.assertFalse(invite.accepted)
        self.assertIsNone(invite.recipient)
