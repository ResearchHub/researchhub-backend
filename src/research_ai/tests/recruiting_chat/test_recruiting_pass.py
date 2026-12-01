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
from purchase.related_models.subscription_model import Subscription
from purchase.services.payment_service import PaymentService
from purchase.services.subscription_service import (
    AlreadySubscribedError,
    NoStripeCustomerError,
    SubscriptionService,
)
from purchase.tests.fake_stripe import FakeStripe
from research_ai.models import RecruitingPass
from research_ai.models.recruiting import RENEWAL_GRACE
from research_ai.services.recruiting_chat.pass_service import (
    DEFAULT_RETURN_PATH,
    MANUAL_PASS_DAYS,
    ONE_OFF_PASS_DAYS,
    RecruitingAlreadySubscribedError,
    RecruitingCheckoutError,
    RecruitingNoBillingError,
    RecruitingPassService,
    safe_return_path,
)
from research_ai.services.usage_budget import grant_invited_tier, resolve_ai_tier
from research_ai.tests.recruiting_chat.helpers import onboard_recruiter

ACCESS_URL = "/api/research_ai/recruiting/access/"
CHECKOUT_URL = "/api/research_ai/recruiting/pass/checkout/"
PORTAL_URL = "/api/research_ai/recruiting/pass/portal/"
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
            current.expires_at + timedelta(days=MANUAL_PASS_DAYS),
        )


class SubscriptionCoverTests(TestCase):
    """When a pass bought by subscription gives access."""

    def setUp(self):
        self.user = _user("subscriber")
        self.service = RecruitingPassService()

    def _subscribed(self, *, starts, expires, **fields):
        subscription = Subscription.objects.create(
            user=self.user,
            purpose=PaymentPurpose.RECRUITING_PASS,
            external_subscription_id=f"sub_{Subscription.objects.count()}",
            **{"status": "active", **fields},
        )
        return _pass(
            self.user, starts=starts, expires=expires, subscription=subscription
        )

    def test_keeps_access_while_a_renewal_is_being_paid(self):
        for status in ("active", "past_due"):
            with self.subTest(status=status):
                # Arrange
                RecruitingPass.objects.all().delete()
                self._subscribed(
                    starts=timedelta(days=-31),
                    expires=timedelta(hours=-2),
                    status=status,
                )

                # Act / Assert
                self.assertTrue(self.service.is_extended(self.user))
                # The period itself is over: nothing paid covers the present.
                self.assertIsNone(self.service.active_until(self.user))

    def test_loses_access_when_the_grace_runs_out(self):
        # Arrange
        self._subscribed(
            starts=timedelta(days=-40),
            expires=-RENEWAL_GRACE - timedelta(minutes=1),
            status="past_due",
        )

        # Act / Assert
        self.assertFalse(self.service.is_extended(self.user))

    def test_no_grace_for_a_subscription_that_will_not_renew(self):
        for fields in (
            {"cancel_at_period_end": True},
            {"status": "canceled"},
            {"status": "unpaid"},
        ):
            with self.subTest(fields=fields):
                # Arrange
                RecruitingPass.objects.all().delete()
                self._subscribed(
                    starts=timedelta(days=-31), expires=timedelta(hours=-2), **fields
                )

                # Act / Assert
                self.assertFalse(self.service.is_extended(self.user))

    def test_a_cancellation_keeps_the_period_already_paid_for(self):
        # Arrange
        paid = self._subscribed(
            starts=timedelta(days=-10),
            expires=timedelta(days=20),
            cancel_at_period_end=True,
        )

        # Act / Assert
        self.assertTrue(self.service.is_extended(self.user))
        self.assertEqual(self.service.active_until(self.user), paid.expires_at)

    def test_a_subscription_ended_early_gives_nothing_more(self):
        # Arrange: cancelled at once by staff, as with a refund.
        self._subscribed(
            starts=timedelta(days=-10),
            expires=timedelta(days=20),
            status="canceled",
            ended_at=timezone.now() - timedelta(minutes=1),
        )

        # Act / Assert
        self.assertFalse(self.service.is_extended(self.user))
        self.assertIsNone(self.service.active_until(self.user))

    def test_an_ended_subscription_does_not_take_away_another_pass(self):
        # Arrange
        self._subscribed(
            starts=timedelta(days=-10),
            expires=timedelta(days=20),
            status="canceled",
            ended_at=timezone.now() - timedelta(minutes=1),
        )
        granted = _pass(self.user, starts=timedelta(days=-1), expires=timedelta(days=5))

        # Act / Assert
        self.assertTrue(self.service.is_extended(self.user))
        self.assertEqual(self.service.active_until(self.user), granted.expires_at)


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
        self.subscriptions = Mock()
        self.subscriptions.create_checkout_session.return_value = "https://pay.test/1"
        self.subscriptions.create_portal_session.return_value = "https://bill.test/1"
        self.service = RecruitingPassService(
            subscription_service=self.subscriptions, frontend_url=FRONTEND + "/"
        )

    def test_creates_a_fifty_dollar_session_returning_to_the_path(self):
        # Act
        url = self.service.create_checkout(self.user, "/recruiting/chats/7?tab=list")

        # Assert
        self.assertEqual(url, "https://pay.test/1")
        kwargs = self.subscriptions.create_checkout_session.call_args.kwargs
        self.assertEqual(kwargs["user"], self.user)
        self.assertEqual(kwargs["purpose"], PaymentPurpose.RECRUITING_PASS)
        self.assertEqual(kwargs["amount"], 5000)
        back = f"{FRONTEND}/recruiting/chats/7?tab=list"
        self.assertEqual(kwargs["success_url"], f"{back}&pass=success")
        self.assertEqual(kwargs["cancel_url"], f"{back}&pass=cancelled")

    def test_an_unsafe_path_returns_to_search(self):
        # Act
        self.service.create_checkout(self.user, "https://evil.example/")
        self.service.create_portal(self.user, "https://evil.example/")

        # Assert
        kwargs = self.subscriptions.create_checkout_session.call_args.kwargs
        back = f"{FRONTEND}/recruiting/search"
        self.assertEqual(kwargs["success_url"], f"{back}?pass=success")
        self.assertEqual(kwargs["cancel_url"], f"{back}?pass=cancelled")
        kwargs = self.subscriptions.create_portal_session.call_args.kwargs
        self.assertEqual(kwargs["return_url"], back)

    def test_errors_are_translated(self):
        checkout = self.subscriptions.create_checkout_session
        portal = self.subscriptions.create_portal_session
        for mock, raised, expected, act in (
            (
                checkout,
                AlreadySubscribedError,
                RecruitingAlreadySubscribedError,
                self.service.create_checkout,
            ),
            (
                checkout,
                RuntimeError,
                RecruitingCheckoutError,
                self.service.create_checkout,
            ),
            (
                portal,
                NoStripeCustomerError,
                RecruitingNoBillingError,
                self.service.create_portal,
            ),
            (
                portal,
                RuntimeError,
                RecruitingCheckoutError,
                self.service.create_portal,
            ),
        ):
            with self.subTest(raised=raised, expected=expected):
                # Arrange
                mock.side_effect = raised("placeholder")

                # Act / Assert
                with self.assertRaises(expected):
                    act(self.user)


@override_settings(BASE_FRONTEND_URL=FRONTEND)
class RecruitingPassApiTests(APITestCase):
    def setUp(self):
        self.recruiter = _user("recruiter", is_staff=True)
        onboard_recruiter(self.recruiter)

    def _with_stripe(self, fake):
        return patch(
            "research_ai.services.recruiting_chat.pass_service.SubscriptionService",
            return_value=SubscriptionService(client=fake),
        )

    def test_checkout_returns_the_stripe_url(self):
        # Arrange
        fake = FakeStripe()
        self.client.force_authenticate(self.recruiter)

        # Act
        with self._with_stripe(fake):
            response = self.client.post(
                CHECKOUT_URL, {"return_path": "/recruiting/chats/3"}, format="json"
            )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(), {"checkout_url": "https://checkout.stripe.test/cs_1"}
        )
        session = fake.sessions[0]
        self.assertEqual(session["mode"], "subscription")
        self.assertEqual(session["line_items"][0]["price_data"]["unit_amount"], 5000)
        self.assertEqual(
            session["success_url"], f"{FRONTEND}/recruiting/chats/3?pass=success"
        )

    def test_checkout_without_a_body_returns_to_search(self):
        # Arrange
        fake = FakeStripe()
        self.client.force_authenticate(self.recruiter)

        # Act
        with self._with_stripe(fake):
            response = self.client.post(CHECKOUT_URL)

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            fake.sessions[0]["cancel_url"],
            f"{FRONTEND}/recruiting/search?pass=cancelled",
        )

    def test_checkout_refuses_a_second_subscription(self):
        # Arrange
        fake = FakeStripe()
        fake.add_subscription("sub_1", user=self.recruiter)
        self.client.force_authenticate(self.recruiter)

        # Act
        with self._with_stripe(fake):
            response = self.client.post(CHECKOUT_URL)

        # Assert
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "recruiting_already_subscribed")

    def test_checkout_reports_a_stripe_failure_as_502(self):
        # Arrange
        fake = FakeStripe()
        fake.checkout.Session.create = Mock(side_effect=RuntimeError("Stripe down"))
        self.client.force_authenticate(self.recruiter)

        # Act
        with self._with_stripe(fake):
            response = self.client.post(CHECKOUT_URL, {}, format="json")

        # Assert
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["code"], "recruiting_checkout_failed")
        self.assertTrue(response.json()["detail"])

    def test_portal_opens_even_without_access_to_the_tool(self):
        # Arrange
        fake = FakeStripe()
        with self._with_stripe(fake):
            self.client.force_authenticate(self.recruiter)
            self.client.post(CHECKOUT_URL)
            self.recruiter.probable_spammer = True
            self.recruiter.save()

            # Act
            refused = self.client.post(CHECKOUT_URL)
            response = self.client.post(
                PORTAL_URL, {"return_path": "/recruiting/chats/3"}, format="json"
            )

        # Assert
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(), {"portal_url": "https://billing.stripe.test/p_1"}
        )
        self.assertEqual(
            fake.portals[0]["return_url"], f"{FRONTEND}/recruiting/chats/3"
        )

    def test_portal_without_a_subscription_is_a_404(self):
        # Arrange
        self.client.force_authenticate(_user("free"))

        # Act
        with self._with_stripe(FakeStripe()):
            response = self.client.post(PORTAL_URL)

        # Assert
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["code"], "recruiting_no_billing")

    def test_portal_needs_a_signed_in_account(self):
        # Act / Assert
        self.assertEqual(self.client.post(PORTAL_URL).status_code, 401)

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
            (default, "needs_onboarding", False, None),
            (lapsed, "needs_onboarding", False, None),
            (with_pass, "needs_onboarding", True, _iso(active.expires_at)),
            (invited, "needs_onboarding", True, None),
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
                        "pass_interval": "month",
                        "subscription": None,
                        "free_searches": 2,
                        "free_searches_left": None if extended else 2,
                        "can_start_search": True,
                        "free_visible_people": 5,
                        "free_followups": 3,
                    },
                )

    def test_access_reports_a_live_subscription(self):
        # Arrange
        period_end = timezone.now() + timedelta(days=12)
        Subscription.objects.create(
            user=self.recruiter,
            purpose=PaymentPurpose.RECRUITING_PASS,
            external_subscription_id="sub_1",
            status="past_due",
            cancel_at_period_end=True,
            current_period_end=period_end,
        )
        Subscription.objects.create(
            user=self.recruiter,
            purpose=PaymentPurpose.RECRUITING_PASS,
            external_subscription_id="sub_ended",
            status="canceled",
        )
        self.client.force_authenticate(self.recruiter)

        # Act
        body = self.client.get(ACCESS_URL).json()

        # Assert
        self.assertEqual(
            body["plan"]["subscription"],
            {
                "status": "past_due",
                "cancel_at_period_end": True,
                "current_period_end": _iso(period_end),
            },
        )


class RecruitingPassInvoiceTests(TestCase):
    """A subscription's paid invoice through the real payment path."""

    def setUp(self):
        self.user = _user("buyer")
        self.stripe = FakeStripe()
        self.stripe.add_subscription("sub_1", user=self.user)
        self.service = SubscriptionService(client=self.stripe)
        self.now = timezone.now().replace(microsecond=0)
        self.month = timedelta(days=30)

    def _pay(self, key, starts, *, days=30, **fields):
        self.stripe.add_invoice(
            key, "sub_1", starts, starts + timedelta(days=days), **fields
        )
        return self.service.record_paid_invoice(key)

    def test_a_paid_invoice_grants_its_period(self):
        # Act
        payment = self._pay("in_1", self.now)

        # Assert
        granted = RecruitingPass.objects.get()
        self.assertEqual(granted.payment, payment)
        self.assertEqual(granted.subscription.external_subscription_id, "sub_1")
        self.assertEqual(granted.source, RecruitingPass.Source.PURCHASE)
        self.assertEqual(
            (granted.starts_at, granted.expires_at),
            (self.now, self.now + self.month),
        )
        self.assertEqual(resolve_ai_tier(self.user).name, "invited")

    def test_a_renewal_continues_the_cover(self):
        # Act
        self._pay("in_1", self.now)
        self._pay("in_2", self.now + self.month)

        # Assert
        self.assertEqual(
            RecruitingPassService().active_until(self.user),
            self.now + self.month * 2,
        )

    def test_a_repeated_event_grants_nothing_more(self):
        # Act
        self._pay("in_1", self.now)
        self._pay("in_1", self.now)

        # Assert
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(RecruitingPass.objects.count(), 1)

    def test_a_subscriber_at_another_price_still_gets_the_period(self):
        # Act
        self._pay("in_1", self.now, amount_paid=3000)

        # Assert
        self.assertTrue(RecruitingPassService().is_extended(self.user))

    def test_an_invoice_handled_after_the_subscription_ended_gives_no_access(self):
        # Arrange: cancelled at once, before the invoice event arrived.
        self.stripe.subscriptions["sub_1"].update(
            status="canceled", ended_at=int(self.now.timestamp()) - 60
        )

        # Act
        self._pay("in_1", self.now - timedelta(minutes=5))

        # Assert
        self.assertEqual(Payment.objects.count(), 1)
        self.assertFalse(RecruitingPassService().is_extended(self.user))

    def test_a_failed_grant_rolls_the_payment_back(self):
        # Arrange
        failing = patch.object(
            RecruitingPassService, "grant_for_invoice", side_effect=RuntimeError("db")
        )

        # Act
        with failing, self.assertRaises(RuntimeError):
            self._pay("in_1", self.now)

        # Assert
        self.assertFalse(Payment.objects.exists())
        self.assertFalse(RecruitingPass.objects.exists())


class OneOffPassTests(TestCase):
    """A checkout opened before passes were subscriptions, and paid since."""

    def setUp(self):
        self.user = _user("buyer")

    def _complete(self, payment_intent="pi_1"):
        session = {
            "id": f"cs_{payment_intent}",
            "mode": "payment",
            "amount_total": 5000,
            "currency": "usd",
            "payment_intent": payment_intent,
            "metadata": {
                "user_id": str(self.user.id),
                "purpose": "RECRUITING_PASS",
            },
        }
        event = {"type": "checkout.session.completed", "data": {"object": session}}
        with patch("stripe.Webhook.construct_event", return_value=event):
            return self.client.post(
                reverse("stripe_webhook"), data="{}", content_type="application/json"
            )

    def test_is_recorded_and_granted_once(self):
        # Act
        responses = [self._complete(), self._complete()]

        # Assert
        self.assertEqual([response.status_code for response in responses], [200, 200])
        payment = Payment.objects.get()
        self.assertEqual(payment.external_payment_id, "pi_1")
        self.assertEqual((payment.amount, payment.currency), (5000, "USD"))
        self.assertEqual(payment.purpose, PaymentPurpose.RECRUITING_PASS)
        self.assertEqual(payment.user, self.user)
        granted = RecruitingPass.objects.get()
        self.assertEqual(granted.payment, payment)
        self.assertIsNone(granted.subscription)
        self.assertEqual(granted.source, RecruitingPass.Source.PURCHASE)
        self.assertEqual(
            granted.expires_at - granted.starts_at, timedelta(days=ONE_OFF_PASS_DAYS)
        )
        self.assertTrue(RecruitingPassService().is_extended(self.user))

    def test_a_repeated_event_is_told_once(self):
        # Arrange
        told = patch.object(RecruitingPassService, "grant_for_one_off")

        # Act
        with told as grant:
            self._complete()
            self._complete()

        # Assert
        grant.assert_called_once_with(Payment.objects.get())

    def test_starts_where_the_current_cover_ends(self):
        # Arrange
        current = _pass(self.user, starts=timedelta(days=-1), expires=timedelta(days=9))

        # Act
        self._complete()

        # Assert
        granted = RecruitingPass.objects.latest("id")
        self.assertEqual(granted.starts_at, current.expires_at)

    def test_granting_again_returns_the_same_pass(self):
        # Arrange
        self._complete()

        # Act
        again = RecruitingPassService().grant_for_one_off(Payment.objects.get())

        # Assert
        self.assertEqual(again, RecruitingPass.objects.get())

    def test_a_failed_grant_rolls_the_payment_back_for_stripe_to_retry(self):
        # Arrange
        failing = patch.object(
            RecruitingPassService, "grant_for_one_off", side_effect=RuntimeError("db")
        )

        # Act
        with failing:
            response = self._complete()

        # Assert
        self.assertEqual(response.status_code, 500)
        self.assertFalse(Payment.objects.exists())

    def test_a_deleted_accounts_payment_is_kept_and_reported(self):
        # Arrange
        get_user_model().all_objects.filter(pk=self.user.pk).update(
            is_removed=True, is_active=False
        )

        # Act
        with self.assertLogs(
            "research_ai.services.recruiting_chat.pass_service", "ERROR"
        ):
            response = self._complete()

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertFalse(RecruitingPass.objects.exists())

    def test_a_new_one_off_checkout_cannot_be_created(self):
        # Act / Assert
        with self.assertRaises(ValueError):
            PaymentService().create_checkout_session(
                user_id=self.user.id, purpose=PaymentPurpose.RECRUITING_PASS, amount=1
            )
