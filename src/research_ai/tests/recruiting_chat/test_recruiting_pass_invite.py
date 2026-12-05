from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from allauth.account.models import EmailAddress, EmailConfirmationHMAC
from allauth.account.signals import user_signed_up
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APITestCase

from research_ai.models import RecruitingPass, RecruitingPassInvite
from research_ai.services.recruiting_chat.pass_service import RecruitingPassService

VERIFY_URL = "/api/auth/register/verify-email/"
EMAIL = "recruiter@example.test"


def _user(email, *, verified):
    user = get_user_model().objects.create_user(
        username=email, email=email, password="password"
    )
    address = EmailAddress.objects.create(
        user=user, email=email, primary=True, verified=verified
    )
    return user, address


class ClaimInvitesTests(TestCase):
    def setUp(self):
        self.service = RecruitingPassService()

    def test_claims_an_invite_for_a_verified_email(self):
        # Arrange
        invite = self.service.invite("Recruiter@Example.test ", days=14)
        user, _ = _user(EMAIL, verified=True)

        # Act
        granted = self.service.claim_invites(user)

        # Assert
        self.assertEqual(len(granted), 1)
        self.assertEqual(granted[0].source, RecruitingPass.Source.MANUAL)
        self.assertEqual(
            granted[0].expires_at - granted[0].starts_at, timedelta(days=14)
        )
        invite.refresh_from_db()
        self.assertEqual(invite.email, EMAIL)
        self.assertEqual(invite.recruiting_pass, granted[0])
        self.assertIsNotNone(invite.claimed_at)
        self.assertTrue(self.service.is_extended(user))

    def test_ignores_an_unverified_email(self):
        # Arrange
        self.service.invite(EMAIL, days=14)
        user, _ = _user(EMAIL, verified=False)

        # Act
        granted = self.service.claim_invites(user)

        # Assert
        self.assertEqual(granted, [])
        self.assertFalse(RecruitingPass.objects.filter(user=user).exists())

    def test_claims_once_and_invites_add_up(self):
        # Arrange
        self.service.invite(EMAIL, days=14)
        self.service.invite(EMAIL, days=10)
        user, _ = _user(EMAIL, verified=True)

        # Act
        first = self.service.claim_invites(user)
        second = self.service.claim_invites(user)

        # Assert
        self.assertEqual(len(first), 2)
        self.assertEqual(second, [])
        self.assertEqual(first[1].starts_at, first[0].expires_at)
        self.assertEqual(RecruitingPass.objects.filter(user=user).count(), 2)


class ClaimOnSignupTests(APITestCase):
    def test_confirming_the_email_claims_the_invite(self):
        # Arrange
        RecruitingPassService().invite(EMAIL, days=14)
        user, address = _user(EMAIL, verified=False)
        key = EmailConfirmationHMAC(address).key

        # Act
        response = self.client.post(VERIFY_URL, {"key": key}, format="json")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertTrue(RecruitingPassService().is_extended(user))

    def test_a_social_signup_with_a_verified_email_claims_the_invite(self):
        # Arrange
        RecruitingPassService().invite(EMAIL, days=14)
        user, _ = _user(EMAIL, verified=True)

        # Act
        user_signed_up.send(sender=user.__class__, request=None, user=user)

        # Assert
        self.assertTrue(RecruitingPassService().is_extended(user))

    def test_a_failed_claim_does_not_fail_the_signup(self):
        # Arrange
        user, _ = _user(EMAIL, verified=True)

        # Act
        with patch.object(
            RecruitingPassService, "claim_invites", side_effect=RuntimeError
        ):
            user_signed_up.send(sender=user.__class__, request=None, user=user)

        # Assert
        self.assertFalse(RecruitingPass.objects.filter(user=user).exists())


class GrantRecruitingPassCommandTests(TestCase):
    def _run(self, *args):
        out = StringIO()
        call_command("grant_recruiting_pass", *args, stdout=out)
        return out.getvalue()

    def test_dry_run_changes_nothing(self):
        # Arrange
        _user(EMAIL, verified=True)

        # Act
        self._run(EMAIL, "--days", "14")
        self._run("nobody@example.test", "--days", "14")

        # Assert
        self.assertFalse(RecruitingPass.objects.exists())
        self.assertFalse(RecruitingPassInvite.objects.exists())

    def test_grants_an_existing_account_now(self):
        # Arrange
        user, _ = _user(EMAIL, verified=True)

        # Act
        self._run(EMAIL.upper(), "--days", "14", "--confirm")

        # Assert
        granted = RecruitingPass.objects.get(user=user)
        self.assertLessEqual(granted.starts_at, timezone.now())
        self.assertEqual(granted.expires_at - granted.starts_at, timedelta(days=14))
        self.assertFalse(RecruitingPassInvite.objects.exists())

    def test_leaves_an_invite_without_an_account(self):
        # Act
        out = self._run(EMAIL, "--days", "14", "--confirm")

        # Assert
        invite = RecruitingPassInvite.objects.get()
        self.assertEqual((invite.email, invite.days), (EMAIL, 14))
        self.assertIn("invite", out)
        self.assertFalse(RecruitingPass.objects.exists())
