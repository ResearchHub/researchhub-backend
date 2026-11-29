import json
from datetime import timedelta
from unittest import TestCase as PlainTestCase
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import serializers
from rest_framework.test import APITestCase

from purchase.related_models.payment_model import Payment, PaymentPurpose
from purchase.services.payment_service import PaymentService
from research_ai.models import RecruitingPass
from research_ai.services.recruiting_chat.pass_service import (
    DEFAULT_RETURN_PATH,
    PASS_DAYS,
    PASS_PRICE_CENTS,
    RecruitingCheckoutError,
    RecruitingPassService,
    safe_return_path,
)
from research_ai.services.usage_budget import grant_invited_tier, resolve_ai_tier
from research_ai.tests.recruiting_chat.helpers import onboard_recruiter

ACCESS_URL = "/api/research_ai/recruiting/access/"
CHECKOUT_URL = "/api/research_ai/recruiting/pass/checkout/"
FRONTEND = "https://app.example.test"


def _user(name, **fields):
    return get_user_model().objects.create_user(
        username=f"{name}@researchhub_test.com",
        email=f"{name}@researchhub_test.com",
        password="password",
        **fields,
    )


def _pass(user, *, starts, expires, **fields):
    now = timezone.now()
    return RecruitingPass.objects.create(
        user=user, starts_at=now + starts, expires_at=now + expires, **fields
    )


def _iso(value):
    return serializers.DateTimeField().to_representation(value)


class RecruitingPassTierTests(TestCase):
    def setUp(self):
        self.user = _user("recruiter")
        self.service = RecruitingPassService()

    def test_an_active_pass_puts_the_account_on_the_invited_tier(self):
        # Arrange
        _pass(self.user, starts=timedelta(days=-1), expires=timedelta(days=29))

        # Act / Assert
        self.assertEqual(resolve_ai_tier(self.user).name, "invited")
        self.assertTrue(self.service.is_extended(self.user))

    def test_an_expired_pass_falls_back_to_the_default_tier(self):
        # Arrange
        _pass(self.user, starts=timedelta(days=-31), expires=timedelta(seconds=-1))

        # Act / Assert
        self.assertEqual(resolve_ai_tier(self.user).name, "default")
        self.assertFalse(self.service.is_extended(self.user))
        self.assertIsNone(self.service.active_until(self.user))

    def test_a_pass_that_has_not_started_does_not_count_yet(self):
        # Arrange
        _pass(self.user, starts=timedelta(days=2), expires=timedelta(days=32))

        # Act / Assert
        self.assertEqual(resolve_ai_tier(self.user).name, "default")
        self.assertIsNone(self.service.active_until(self.user))

    def test_back_to_back_passes_read_as_one_cover(self):
        # Arrange
        first = _pass(self.user, starts=timedelta(days=-1), expires=timedelta(days=29))
        second = RecruitingPass.objects.create(
            user=self.user,
            starts_at=first.expires_at,
            expires_at=first.expires_at + timedelta(days=30),
        )
        # After a gap: not part of the cover.
        RecruitingPass.objects.create(
            user=self.user,
            starts_at=second.expires_at + timedelta(days=1),
            expires_at=second.expires_at + timedelta(days=31),
        )

        # Act / Assert
        self.assertEqual(self.service.active_until(self.user), second.expires_at)

    def test_blocked_beats_a_pass(self):
        # Arrange
        user = _user("spammer", probable_spammer=True)
        _pass(user, starts=timedelta(days=-1), expires=timedelta(days=29))

        # Act / Assert
        self.assertEqual(resolve_ai_tier(user).name, "blocked")
        self.assertFalse(self.service.is_extended(user))

    def test_privileged_stays_above_a_pass(self):
        # Arrange
        user = _user("staff", is_staff=True)
        _pass(user, starts=timedelta(days=-1), expires=timedelta(days=29))

        # Act / Assert
        self.assertEqual(resolve_ai_tier(user).name, "privileged")
        self.assertTrue(self.service.is_extended(user))

    def test_extended_without_a_pass_for_hand_grants_and_staff(self):
        # Arrange
        invited = _user("invited")
        grant_invited_tier(invited)
        staff = _user("staff", is_staff=True)

        for user in (invited, staff):
            with self.subTest(user=user.email):
                # Act
                plan = self.service.plan(user)

                # Assert
                self.assertTrue(plan["extended"])
                self.assertIsNone(plan["pass_expires_at"])

    def test_grant_manual_extends_the_current_cover(self):
        # Arrange
        current = _pass(
            self.user, starts=timedelta(days=-10), expires=timedelta(days=20)
        )

        # Act
        granted = self.service.grant_manual(self.user)

        # Assert
        self.assertEqual(granted.source, RecruitingPass.Source.MANUAL)
        self.assertEqual(granted.starts_at, current.expires_at)
        self.assertEqual(
            self.service.active_until(self.user),
            current.expires_at + timedelta(days=PASS_DAYS),
        )


class SafeReturnPathTests(PlainTestCase):
    def test_keeps_a_recruiting_path_with_or_without_a_query(self):
        for path in ("/recruiting/search", "/recruiting/chats/12?tab=list"):
            with self.subTest(path=path):
                self.assertEqual(safe_return_path(path), path)

    def test_replaces_anything_else(self):
        for value in (
            None,
            "",
            42,
            {"path": "/recruiting/x"},
            "/settings",
            "/recruitingx",
            "recruiting/search",
            "https://evil.example/recruiting/x",
            "//evil.example/recruiting/x",
            "/recruiting/../admin",
            "/recruiting/./x",
            "/recruiting/x#frag",
            "/recruiting/x\\y",
            "/recruiting/x y",
            "/recruiting/\nx",
            "/recruiting/" + "x" * 600,
        ):
            with self.subTest(value=value):
                self.assertEqual(safe_return_path(value), DEFAULT_RETURN_PATH)


class RecruitingPassCheckoutServiceTests(TestCase):
    def setUp(self):
        self.user = _user("recruiter")
        self.payments = Mock()
        self.payments.create_checkout_session.return_value = {
            "id": "cs_test_1",
            "url": "https://checkout.stripe.test/cs_test_1",
        }
        self.service = RecruitingPassService(
            payment_service=self.payments, frontend_url=FRONTEND + "/"
        )

    def test_creates_a_fifty_dollar_session_returning_to_the_path(self):
        # Act
        url = self.service.create_checkout(self.user, "/recruiting/chats/7?tab=list")

        # Assert
        self.assertEqual(url, "https://checkout.stripe.test/cs_test_1")
        kwargs = self.payments.create_checkout_session.call_args.kwargs
        self.assertEqual(kwargs["user_id"], self.user.id)
        self.assertEqual(kwargs["purpose"], PaymentPurpose.RECRUITING_PASS)
        self.assertEqual(kwargs["amount"], 5000)
        back = f"{FRONTEND}/recruiting/chats/7?tab=list"
        self.assertEqual(kwargs["success_url"], f"{back}&pass=success")
        self.assertEqual(kwargs["cancel_url"], f"{back}&pass=cancelled")

    def test_an_unsafe_path_returns_to_search(self):
        # Act
        self.service.create_checkout(self.user, "https://evil.example/")

        # Assert
        kwargs = self.payments.create_checkout_session.call_args.kwargs
        back = f"{FRONTEND}/recruiting/search"
        self.assertEqual(kwargs["success_url"], f"{back}?pass=success")
        self.assertEqual(kwargs["cancel_url"], f"{back}?pass=cancelled")

    def test_a_stripe_failure_raises_a_checkout_error(self):
        # Arrange
        self.payments.create_checkout_session.side_effect = RuntimeError("down")

        # Act / Assert
        with self.assertRaises(RecruitingCheckoutError):
            self.service.create_checkout(self.user)


@override_settings(BASE_FRONTEND_URL=FRONTEND)
class RecruitingPassApiTests(APITestCase):
    def setUp(self):
        self.recruiter = _user("recruiter", is_staff=True)
        onboard_recruiter(self.recruiter)

    @patch("stripe.checkout.Session.create")
    def test_checkout_returns_the_stripe_url(self, create):
        # Arrange
        create.return_value = {"id": "cs_1", "url": "https://checkout.stripe.test/1"}
        self.client.force_authenticate(self.recruiter)

        # Act
        response = self.client.post(
            CHECKOUT_URL, {"return_path": "/recruiting/chats/3"}, format="json"
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(), {"checkout_url": "https://checkout.stripe.test/1"}
        )
        kwargs = create.call_args.kwargs
        self.assertEqual(kwargs["mode"], "payment")
        self.assertEqual(kwargs["line_items"][0]["price_data"]["unit_amount"], 5000)
        self.assertEqual(
            kwargs["line_items"][0]["price_data"]["product_data"]["name"],
            "ResearchHub Recruiting pass (30 days)",
        )
        self.assertEqual(
            kwargs["metadata"],
            {"user_id": str(self.recruiter.id), "purpose": "RECRUITING_PASS"},
        )
        self.assertEqual(
            kwargs["success_url"], f"{FRONTEND}/recruiting/chats/3?pass=success"
        )

    @patch("stripe.checkout.Session.create")
    def test_checkout_without_a_body_returns_to_search(self, create):
        # Arrange
        create.return_value = {"id": "cs_1", "url": "https://checkout.stripe.test/1"}
        self.client.force_authenticate(self.recruiter)

        # Act
        response = self.client.post(CHECKOUT_URL)

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            create.call_args.kwargs["cancel_url"],
            f"{FRONTEND}/recruiting/search?pass=cancelled",
        )

    @patch("stripe.checkout.Session.create", side_effect=RuntimeError("Stripe down"))
    def test_checkout_reports_a_stripe_failure_as_502(self, _create):
        # Arrange
        self.client.force_authenticate(self.recruiter)

        # Act
        response = self.client.post(CHECKOUT_URL, {}, format="json")

        # Assert
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["code"], "recruiting_checkout_failed")
        self.assertTrue(response.json()["detail"])

    def test_checkout_needs_onboarding(self):
        # Arrange
        self.client.force_authenticate(_user("new_staff", is_staff=True))

        # Act
        response = self.client.post(CHECKOUT_URL, {}, format="json")

        # Assert
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "recruiting_onboarding_required")

    def test_access_reports_the_plan_for_every_kind_of_account(self):
        # Arrange
        default = _user("default")
        with_pass = _user("with_pass")
        active = _pass(with_pass, starts=timedelta(days=-1), expires=timedelta(days=29))
        lapsed = _user("lapsed")
        _pass(lapsed, starts=timedelta(days=-40), expires=timedelta(days=-10))
        invited = _user("invited")
        grant_invited_tier(invited)
        cases = (
            (default, "unavailable", False, None),
            (lapsed, "unavailable", False, None),
            (with_pass, "unavailable", True, _iso(active.expires_at)),
            (invited, "unavailable", True, None),
            (self.recruiter, "ready", True, None),
        )
        for user, access_status, extended, expires in cases:
            with self.subTest(user=user.email):
                self.client.force_authenticate(user)

                # Act
                body = self.client.get(ACCESS_URL).json()

                # Assert
                self.assertEqual(body["status"], access_status)
                self.assertEqual(
                    body["plan"],
                    {
                        "extended": extended,
                        "pass_expires_at": expires,
                        "pass_price_usd": 50,
                        "pass_days": 30,
                        "free_searches": 2,
                        "free_searches_left": None if extended else 2,
                        "can_start_search": True,
                        "free_visible_people": 5,
                        "free_followups": 3,
                    },
                )


class RecruitingPassWebhookTests(TestCase):
    """Stripe's ``checkout.session.completed`` through the real payment path."""

    def setUp(self):
        self.user = _user("buyer")
        self.url = reverse("stripe_webhook")

    def _event(self, payment_intent="pi_pass_1", amount=PASS_PRICE_CENTS):
        return {
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": f"cs_{payment_intent}",
                    "amount_total": amount,
                    "currency": "usd",
                    "payment_intent": payment_intent,
                    "metadata": {
                        "user_id": str(self.user.id),
                        "purpose": "RECRUITING_PASS",
                    },
                }
            },
        }

    def _deliver(self, event):
        with patch("stripe.Webhook.construct_event", return_value=event):
            return self.client.post(
                self.url,
                data=json.dumps(event),
                content_type="application/json",
                headers={"Stripe-Signature": "signature"},
            )

    def test_a_completed_checkout_records_the_payment_and_grants_a_pass(self):
        # Act
        response = self._deliver(self._event())

        # Assert
        self.assertEqual(response.status_code, 200)
        payment = Payment.objects.get(external_payment_id="pi_pass_1")
        self.assertEqual(payment.purpose, PaymentPurpose.RECRUITING_PASS)
        self.assertEqual(payment.amount, 5000)
        self.assertEqual(payment.user, self.user)
        granted = RecruitingPass.objects.get(user=self.user)
        self.assertEqual(granted.payment, payment)
        self.assertEqual(granted.source, RecruitingPass.Source.PURCHASE)
        self.assertEqual(granted.expires_at - granted.starts_at, timedelta(days=30))
        self.assertLess(abs(granted.starts_at - timezone.now()), timedelta(minutes=1))
        self.assertEqual(resolve_ai_tier(self.user).name, "invited")

    def test_a_repeated_event_grants_nothing_more(self):
        # Act
        first = self._deliver(self._event())
        second = self._deliver(self._event())

        # Assert
        self.assertEqual((first.status_code, second.status_code), (200, 200))
        self.assertEqual(Payment.objects.filter(user=self.user).count(), 1)
        self.assertEqual(RecruitingPass.objects.filter(user=self.user).count(), 1)

    def test_buying_while_a_pass_is_active_extends_it_by_thirty_days(self):
        # Arrange
        current = _pass(
            self.user, starts=timedelta(days=-20), expires=timedelta(days=10)
        )

        # Act
        self._deliver(self._event())

        # Assert
        new = RecruitingPass.objects.exclude(id=current.id).get()
        self.assertEqual(new.starts_at, current.expires_at)
        self.assertEqual(
            RecruitingPassService().active_until(self.user),
            current.expires_at + timedelta(days=30),
        )

    def test_a_payment_below_the_price_is_recorded_without_a_pass(self):
        # Act
        response = self._deliver(self._event(amount=100))

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            Payment.objects.filter(external_payment_id="pi_pass_1").exists()
        )
        self.assertFalse(RecruitingPass.objects.exists())

    def test_a_failed_grant_rolls_the_payment_back_for_stripe_to_retry(self):
        # Arrange
        with patch.object(
            RecruitingPassService, "grant_for_payment", side_effect=RuntimeError("db")
        ):
            # Act
            failed = self._deliver(self._event())

        retried = self._deliver(self._event())

        # Assert
        self.assertEqual(failed.status_code, 500)
        self.assertEqual(retried.status_code, 200)
        self.assertEqual(Payment.objects.filter(user=self.user).count(), 1)
        self.assertEqual(RecruitingPass.objects.filter(user=self.user).count(), 1)

    def test_grant_for_payment_is_idempotent(self):
        # Arrange
        payment = PaymentService().insert_payment_from_checkout_session(
            self._event()["data"]["object"]
        )

        # Act
        again = RecruitingPassService().grant_for_payment(payment)

        # Assert
        self.assertEqual(again, RecruitingPass.objects.get(payment=payment))
        self.assertEqual(RecruitingPass.objects.count(), 1)
