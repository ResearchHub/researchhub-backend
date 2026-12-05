from datetime import timedelta

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APITestCase

from research_ai.models import (
    AgentConversation,
    AgentConversationMessage,
    RecruitingPass,
    RecruitingPassInvite,
)
from research_ai.services.recruiting_chat.limits import RECRUITING_WORKFLOW
from user.tests.helpers import create_hub_editor, create_random_default_user

BASE = "/api/research_ai/recruiting/admin"


def _recruiter(email, *, searches=0):
    user = get_user_model().objects.create_user(
        username=email, email=email, password="password"
    )
    for _ in range(searches):
        chat = AgentConversation.objects.create(user=user, workflow=RECRUITING_WORKFLOW)
        AgentConversationMessage.objects.create(
            conversation=chat,
            sequence=1,
            role=AgentConversationMessage.Role.USER,
            content="brief",
        )
    return user


class RecruitingAdminAccessTests(APITestCase):
    def test_refuses_ordinary_accounts(self):
        # Arrange
        self.client.force_authenticate(create_random_default_user("plain"))

        # Act
        responses = [
            self.client.get(f"{BASE}/accounts/"),
            self.client.post(f"{BASE}/grants/", {"email": "a@b.test", "days": 3}),
        ]

        # Assert
        self.assertEqual([r.status_code for r in responses], [403, 403])

    def test_refuses_hub_editors(self):
        # Arrange
        editor, _ = create_hub_editor("editor", "Hub")
        self.client.force_authenticate(editor)

        # Act
        response = self.client.get(f"{BASE}/accounts/")

        # Assert
        self.assertEqual(response.status_code, 403)


class RecruitingAdminTests(APITestCase):
    def setUp(self):
        self.moderator = create_random_default_user("mod", moderator=True)
        self.client.force_authenticate(self.moderator)

    def test_lists_recruiters_with_searches_and_access(self):
        # Arrange
        searcher = _recruiter("searcher@example.test", searches=2)
        _recruiter("bystander@example.test")

        # Act
        response = self.client.get(f"{BASE}/accounts/")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 1)
        row = response.data["results"][0]
        self.assertEqual(row["id"], searcher.pk)
        self.assertEqual(row["searches"], 2)
        self.assertEqual(row["author_id"], searcher.author_profile.pk)
        self.assertEqual(row["access"], "free")
        self.assertIsNotNone(row["first_seen_at"])

    def test_filters_by_query(self):
        # Arrange
        _recruiter("alpha@example.test", searches=1)
        _recruiter("beta@example.test", searches=1)

        # Act
        response = self.client.get(f"{BASE}/accounts/", {"q": "BETA"})

        # Assert
        self.assertEqual(
            [r["email"] for r in response.data["results"]], ["beta@example.test"]
        )

    def test_grants_an_account_by_id(self):
        # Arrange
        user = _recruiter("granted@example.test", searches=1)

        # Act
        response = self.client.post(
            f"{BASE}/grants/", {"user_id": user.pk, "days": 14}, format="json"
        )

        # Assert
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["granted"], "pass")
        self.assertEqual(response.data["account"]["searches"], 1)
        self.assertEqual(response.data["account"]["access"], "pass")
        self.assertTrue(response.data["account"]["has_hand_grant"])
        granted = RecruitingPass.objects.get(user=user)
        self.assertEqual(granted.granted_by, self.moderator)
        self.assertEqual(granted.expires_at - granted.starts_at, timedelta(days=14))

    def test_an_email_with_an_account_grants_it_now(self):
        # Arrange
        user = _recruiter("existing@example.test", searches=1)

        # Act
        response = self.client.post(
            f"{BASE}/grants/",
            {"email": "Existing@Example.test", "days": 14},
            format="json",
        )

        # Assert
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["granted"], "pass")
        self.assertEqual(response.data["account"]["id"], user.pk)
        self.assertFalse(RecruitingPassInvite.objects.exists())

    def test_an_email_without_an_account_leaves_an_invite(self):
        # Act
        response = self.client.post(
            f"{BASE}/grants/", {"email": "New@Example.test", "days": 14}, format="json"
        )
        listed = self.client.get(f"{BASE}/invites/")

        # Assert
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["granted"], "invite")
        invite = RecruitingPassInvite.objects.get()
        self.assertEqual(
            (invite.email, invite.days, invite.created_by),
            ("new@example.test", 14, self.moderator),
        )
        self.assertEqual([r["id"] for r in listed.data["results"]], [invite.pk])

    def test_rejects_a_bad_grant(self):
        # Act
        responses = [
            self.client.post(f"{BASE}/grants/", {"days": 14}, format="json"),
            self.client.post(
                f"{BASE}/grants/", {"email": "a@b.test", "days": 0}, format="json"
            ),
        ]

        # Assert
        self.assertEqual([r.status_code for r in responses], [400, 400])

    def test_revoke_ends_hand_grants_but_not_purchases(self):
        # Arrange
        user = _recruiter("revoked@example.test", searches=1)
        now = timezone.now()
        purchased = RecruitingPass.objects.create(
            user=user,
            starts_at=now - timedelta(days=1),
            expires_at=now + timedelta(days=5),
            source=RecruitingPass.Source.PURCHASE,
        )
        self.client.post(
            f"{BASE}/grants/", {"user_id": user.pk, "days": 14}, format="json"
        )

        # Act
        response = self.client.post(f"{BASE}/accounts/{user.pk}/revoke/")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["revoked"], 1)
        self.assertFalse(response.data["account"]["has_hand_grant"])
        self.assertEqual(
            response.data["account"]["pass_expires_at"],
            purchased.expires_at,
        )
        hand = RecruitingPass.objects.get(source=RecruitingPass.Source.MANUAL)
        self.assertLessEqual(hand.expires_at, timezone.now())

    def test_revoke_ends_a_hand_grant_that_has_not_started(self):
        # Arrange
        user = _recruiter("later@example.test", searches=1)
        self.client.post(
            f"{BASE}/grants/", {"user_id": user.pk, "days": 5}, format="json"
        )
        self.client.post(
            f"{BASE}/grants/", {"user_id": user.pk, "days": 5}, format="json"
        )

        # Act
        response = self.client.post(f"{BASE}/accounts/{user.pk}/revoke/")

        # Assert
        self.assertEqual(response.data["revoked"], 2)
        self.assertEqual(response.data["account"]["access"], "free")

    def test_withdraws_an_unclaimed_invite(self):
        # Arrange
        invite = RecruitingPassInvite.objects.create(email="x@example.test", days=3)

        # Act
        first = self.client.delete(f"{BASE}/invites/{invite.pk}/")
        second = self.client.delete(f"{BASE}/invites/{invite.pk}/")

        # Assert
        self.assertEqual((first.status_code, second.status_code), (204, 404))
        self.assertFalse(RecruitingPassInvite.objects.exists())
