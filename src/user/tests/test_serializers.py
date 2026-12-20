import io
import json
import time
from datetime import timedelta
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from PIL import Image
from rest_framework.test import APIClient

from purchase.models import Balance
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from reputation.distributions import Distribution as Dist
from reputation.distributor import Distributor
from reputation.models import Distribution, Withdrawal
from user.models import Organization, UserVerification
from user.serializers import (
    AuthorEditableSerializer,
    AuthorSerializer,
    DynamicUserSerializer,
    OrganizationSerializer,
    UserEditableSerializer,
    UserSerializer,
)
from user.tests.helpers import create_user
from utils.turnstile import TurnstileService


class UserSerializersTests(TestCase):
    def setUp(self):
        self.user = create_user(first_name="Serializ")

    def test_author_serializer_succeeds_without_user_or_university(self):
        data = {
            "first_name": "Ray",
            "last_name": "Man",
        }
        serializer = AuthorSerializer(data=data)
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_author_serializer_without_orcid_sends_null(self):
        serializer = AuthorSerializer(self.user.author_profile)
        json_data = json.dumps(serializer.data)
        self.assertIn('"orcid_id": null', json_data)

    def test_user_serializer_is_verified(self):
        # Arrange
        UserVerification.objects.create(
            user=self.user,
            status=UserVerification.Status.APPROVED,
        )

        # Act
        serializer = UserEditableSerializer(self.user)

        # Assert
        self.assertTrue(serializer.data["is_verified"])

    def test_user_serializer_is_not_verified(self):
        # Arrange
        UserVerification.objects.create(
            user=self.user,
            status=UserVerification.Status.DECLINED,
        )

        # Act
        serializer = UserEditableSerializer(self.user)

        # Assert
        self.assertFalse(serializer.data["is_verified"])

    def test_dynamic_serializer_ships_only_included_fields_in_order(self):
        # Act
        data = DynamicUserSerializer(
            self.user, _include_fields=("last_name", "id", "first_name")
        ).data

        # Assert
        self.assertEqual(list(data), ["id", "first_name", "last_name"])
        self.assertEqual(data["first_name"], self.user.public_first_name)

    def test_dynamic_serializer_excludes_from_included_fields(self):
        # Act
        data = DynamicUserSerializer(
            self.user,
            _include_fields=("id", "first_name"),
            _exclude_fields=("first_name",),
        ).data

        # Assert
        self.assertEqual(list(data), ["id"])


def _image_upload(image_format, name="blob", content_type="image/png"):
    buffer = io.BytesIO()
    Image.new("RGB", (1, 1)).save(buffer, format=image_format)
    return SimpleUploadedFile(name, buffer.getvalue(), content_type=content_type)


class AuthorEditableSerializerProfileImageTests(TestCase):
    def setUp(self):
        self.author = create_user().author_profile

    def _validate(self, profile_image):
        serializer = AuthorEditableSerializer(
            self.author, data={"profile_image": profile_image}, partial=True
        )
        return serializer.is_valid(), serializer

    def test_accepts_supported_formats_named_and_typed_by_content(self):
        cases = [
            ("PNG", ".png", "image/png"),
            ("JPEG", ".jpg", "image/jpeg"),
            ("GIF", ".gif", "image/gif"),
            ("WEBP", ".webp", "image/webp"),
        ]
        for image_format, extension, content_type in cases:
            with self.subTest(image_format=image_format):
                # Arrange
                upload = _image_upload(
                    image_format, name="spam.html", content_type="text/html"
                )

                # Act
                is_valid, serializer = self._validate(upload)

                # Assert
                self.assertTrue(is_valid, serializer.errors)
                profile_image = serializer.validated_data["profile_image"]
                self.assertTrue(profile_image.name.endswith(extension))
                self.assertEqual(profile_image.content_type, content_type)
                self.assertEqual(profile_image.tell(), 0)

    def test_accepts_multi_picture_jpeg_as_jpeg(self):
        # Arrange
        buffer = io.BytesIO()
        frames = [Image.new("RGB", (1, 1), color) for color in ("red", "blue")]
        frames[0].save(buffer, format="MPO", save_all=True, append_images=frames[1:])
        upload = SimpleUploadedFile(
            "photo.jpg", buffer.getvalue(), content_type="image/jpeg"
        )

        # Act
        is_valid, serializer = self._validate(upload)

        # Assert
        self.assertTrue(is_valid, serializer.errors)
        profile_image = serializer.validated_data["profile_image"]
        self.assertTrue(profile_image.name.endswith(".jpg"))
        self.assertEqual(profile_image.content_type, "image/jpeg")

    def test_rejects_html_disguised_as_image(self):
        # Arrange
        upload = SimpleUploadedFile(
            "avatar.png", b"<html><body>spam</body></html>", content_type="image/png"
        )

        # Act
        is_valid, serializer = self._validate(upload)

        # Assert
        self.assertFalse(is_valid)
        self.assertIn("profile_image", serializer.errors)

    def test_rejects_unsupported_image_format(self):
        # Arrange
        upload = _image_upload("BMP", name="avatar.bmp", content_type="image/bmp")

        # Act
        is_valid, serializer = self._validate(upload)

        # Assert
        self.assertFalse(is_valid)
        self.assertIn("profile_image", serializer.errors)

    def test_accepts_null_to_clear_profile_image(self):
        # Act
        is_valid, serializer = self._validate(None)

        # Assert
        self.assertTrue(is_valid, serializer.errors)
        self.assertIsNone(serializer.validated_data["profile_image"])


class OrganizationSerializerCoverImageTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(
            name="Test Org", slug="test-org-cover-image"
        )

    def _validate(self, cover_image):
        serializer = OrganizationSerializer(
            self.organization, data={"cover_image": cover_image}, partial=True
        )
        return serializer.is_valid(), serializer

    def test_accepts_image_named_and_typed_by_content(self):
        # Arrange
        upload = _image_upload("PNG", name="spam.html", content_type="text/html")

        # Act
        is_valid, serializer = self._validate(upload)

        # Assert
        self.assertTrue(is_valid, serializer.errors)
        cover_image = serializer.validated_data["cover_image"]
        self.assertTrue(cover_image.name.endswith(".png"))
        self.assertEqual(cover_image.content_type, "image/png")

    def test_rejects_html_disguised_as_image(self):
        # Arrange
        upload = SimpleUploadedFile(
            "cover.png", b"<html><body>spam</body></html>", content_type="image/png"
        )

        # Act
        is_valid, serializer = self._validate(upload)

        # Assert
        self.assertFalse(is_valid)
        self.assertIn("cover_image", serializer.errors)

    def test_accepts_null_to_clear_cover_image(self):
        # Act
        is_valid, serializer = self._validate(None)

        # Assert
        self.assertTrue(is_valid, serializer.errors)
        self.assertIsNone(serializer.validated_data["cover_image"])


class UserBalancesSerializerTests(TestCase):
    def setUp(self):
        self.user = create_user(first_name="BalanceTest")
        self.other_user = create_user(email="other@researchhub.com")

        # Create exchange rate: 1 RSC = 0.5 USD (or 1 USD = 2 RSC)
        RscExchangeRate.objects.create(rate=0.5, real_rate=0.5)

        # Give user some RSC balance
        distribution = Dist("REWARD", 1000, give_rep=False)
        distributor = Distributor(
            distribution, self.user, self.user, time.time(), self.user
        )
        distributor.distribute()

    def test_user_serializer_balances_returns_for_own_user(self):
        """UserSerializer should return balances when user views own profile"""
        serializer = UserSerializer(
            self.user,
            context={"user": self.user},
        )
        # Set read_only to False to enable balance display
        serializer.read_only = False

        balances = serializer.data["balances"]

        self.assertIsNotNone(balances)
        self.assertEqual(balances["rsc"], 1000)
        self.assertEqual(balances["rsc_locked"], 0)
        self.assertEqual(balances["total_rsc"], 1000)
        # total_usd_cents = 1000 RSC * 0.5 rate * 100 = 50000
        self.assertEqual(balances["total_usd_cents"], 50000)

    def test_user_serializer_balances_returns_none_for_other_user(self):
        """UserSerializer should return None for balances when viewing another user"""
        serializer = UserSerializer(
            self.user,
            context={"user": self.other_user},
        )
        serializer.read_only = False

        self.assertIsNone(serializer.data["balances"])

    def test_user_serializer_balance_backwards_compatible(self):
        """
        UserSerializer should still return top-level balance for backwards compatibility
        """
        serializer = UserSerializer(
            self.user,
            context={"user": self.user},
        )
        serializer.read_only = False

        self.assertEqual(serializer.data["balance"], 1000)

    def test_user_editable_serializer_balances_returns_for_own_user(self):
        """UserEditableSerializer should return balances when user views own profile"""
        serializer = UserEditableSerializer(
            self.user,
            context={"user": self.user},
        )

        balances = serializer.data["balances"]

        self.assertIsNotNone(balances)
        self.assertEqual(balances["rsc"], 1000)
        self.assertEqual(balances["rsc_locked"], 0)
        self.assertEqual(balances["total_rsc"], 1000)
        self.assertEqual(balances["total_usd_cents"], 50000)

    def test_user_editable_serializer_balances_returns_none_for_other_user(self):
        """
        UserEditableSerializer should return None for balances when viewing another user
        """
        serializer = UserEditableSerializer(
            self.user,
            context={"user": self.other_user},
        )

        self.assertIsNone(serializer.data["balances"])

    def test_user_editable_serializer_backwards_compatible(self):
        """
        UserEditableSerializer should still return top-level balance and locked_balance
        """
        serializer = UserEditableSerializer(
            self.user,
            context={"user": self.user},
        )

        self.assertEqual(serializer.data["balance"], 1000)
        self.assertEqual(serializer.data["locked_balance"], 0)

    def test_dynamic_user_serializer_balances_returns_for_own_user(self):
        """DynamicUserSerializer should return balances when user views own profile"""
        serializer = DynamicUserSerializer(
            self.user,
            context={"user": self.user},
        )

        balances = serializer.data["balances"]

        self.assertIsNotNone(balances)
        self.assertEqual(balances["rsc"], 1000)
        self.assertEqual(balances["rsc_locked"], 0)
        self.assertEqual(balances["total_rsc"], 1000)
        self.assertEqual(balances["total_usd_cents"], 50000)

    def test_dynamic_user_serializer_balances_returns_none_for_other_user(self):
        """
        DynamicUserSerializer should return None for balances when viewing another user
        """
        serializer = DynamicUserSerializer(
            self.user,
            context={"user": self.other_user},
        )

        self.assertIsNone(serializer.data["balances"])

    def test_balances_with_locked_rsc(self):
        """Balances should include locked RSC in totals"""
        # Lock some RSC for the user
        from purchase.models import Balance

        Balance.objects.create(
            user=self.user,
            content_type=ContentType.objects.get_for_model(Distribution),
            object_id=1,
            amount=200,
            is_locked=True,
        )

        serializer = UserEditableSerializer(
            self.user,
            context={"user": self.user},
        )

        balances = serializer.data["balances"]

        self.assertEqual(balances["rsc"], 1000)
        self.assertEqual(balances["rsc_locked"], 200)
        self.assertEqual(balances["rsc_funding_credits"], 200)
        self.assertEqual(balances["rsc_promotional"], 0)
        # total_rsc = 1200 RSC
        self.assertEqual(balances["total_rsc"], 1200)
        # total_usd_cents = 1200 RSC * 0.5 * 100 = 60000
        self.assertEqual(balances["total_usd_cents"], 60000)

    def test_balances_with_promotional_rsc(self):
        """Promotional RSC is reported both in rsc_locked and its own field"""
        # Arrange
        Balance.objects.create(
            user=self.user,
            content_type=ContentType.objects.get_for_model(Distribution),
            object_id=1,
            amount=200,
            is_locked=True,
            lock_type=Balance.LockType.PROMOTIONAL,
        )

        # Act
        serializer = UserEditableSerializer(
            self.user,
            context={"user": self.user},
        )
        data = serializer.data

        # Assert
        self.assertEqual(data["balances"]["rsc_locked"], 200)
        self.assertEqual(data["balances"]["rsc_funding_credits"], 0)
        self.assertEqual(data["balances"]["rsc_promotional"], 200)
        self.assertEqual(data["promotional_balance"], 200)

    def test_balances_with_zero_balances(self):
        """Balances should work correctly with zero balances"""
        new_user = create_user(email="newuser@researchhub.com")

        serializer = UserEditableSerializer(
            new_user,
            context={"user": new_user},
        )

        balances = serializer.data["balances"]

        self.assertIsNotNone(balances)
        self.assertEqual(balances["rsc"], 0)
        self.assertEqual(balances["rsc_locked"], 0)
        self.assertEqual(balances["rsc_funding_credits"], 0)
        self.assertEqual(balances["rsc_promotional"], 0)
        self.assertEqual(balances["total_rsc"], 0)
        self.assertEqual(balances["total_usd_cents"], 0)


class UserBalanceHistorySerializerTests(TestCase):
    def setUp(self):
        RscExchangeRate.objects.create(rate=0.5, real_rate=0.5)

        self.user = create_user(email="balancehistory@researchhub.com")
        # Ensure all balance records below are newer than clicked_on_balance_date.
        self.user.clicked_on_balance_date = timezone.now() - timedelta(days=1)
        self.user.save(update_fields=["clicked_on_balance_date"])

        # Earned: REWARD distribution contributes +1000 to balance history.
        reward = Dist("REWARD", 1000, give_rep=False)
        Distributor(reward, self.user, self.user, time.time(), self.user).distribute()

        # Deposit: DEPOSIT distribution of +500 must be excluded.
        deposit = Dist("DEPOSIT", 500, give_rep=False)
        Distributor(deposit, self.user, self.user, time.time(), self.user).distribute()

        # Withdrawal: -200 balance row tied to a Withdrawal must be excluded.
        withdrawal = Withdrawal.objects.create(
            user=self.user,
            amount="200",
            from_address="0x0",
            to_address="0x1",
        )
        Balance.objects.create(
            user=self.user,
            content_type=ContentType.objects.get_for_model(Withdrawal),
            object_id=withdrawal.id,
            amount="-200",
        )

    def test_balance_history_excludes_deposits_and_withdrawals(self):
        serializer = UserEditableSerializer(
            self.user,
            context={"user": self.user},
        )

        self.assertEqual(int(serializer.data["balance_history"]), 1000)


@override_settings(TURNSTILE_ENABLED=True, TURNSTILE_SECRET_KEY="secret")
class RegistrationTurnstileTests(TestCase):
    def setUp(self):
        self.mailchimp_patcher = patch("oauth.signals.UserSignupService")
        self.mailchimp_patcher.start()
        self.addCleanup(self.mailchimp_patcher.stop)
        self.client = APIClient()
        self.payload = {
            "email": "newuser@example.com",
            "password1": "testpassword123!",
            "password2": "testpassword123!",
            "first_name": "Test",
            "last_name": "User",
        }

    def test_registration_succeeds_with_a_valid_token(self):
        # Arrange
        with patch.object(TurnstileService, "verify", return_value=True) as verify:
            # Act
            response = self.client.post(
                "/api/auth/register/", {**self.payload, "turnstile_token": "good"}
            )

        # Assert
        self.assertEqual(response.status_code, 201)
        verify.assert_called_once()

    def test_registration_is_rejected_without_a_token(self):
        # Arrange / Act
        response = self.client.post("/api/auth/register/", self.payload)

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertIn("turnstile_token", response.json())

    def test_registration_is_rejected_when_the_token_fails_verification(self):
        # Arrange
        with patch.object(TurnstileService, "verify", return_value=False):
            # Act
            response = self.client.post(
                "/api/auth/register/", {**self.payload, "turnstile_token": "bad"}
            )

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertIn("turnstile_token", response.json())

    @override_settings(TURNSTILE_ENABLED=False)
    def test_registration_succeeds_without_a_token_while_disabled(self):
        # Arrange / Act
        response = self.client.post("/api/auth/register/", self.payload)

        # Assert
        self.assertEqual(response.status_code, 201)
