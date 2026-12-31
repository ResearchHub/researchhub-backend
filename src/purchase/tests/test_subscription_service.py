from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import stripe
from django.core.cache import cache
from django.db import transaction
from django.test import TestCase
from django.urls import reverse

from purchase.events import subscription_invoice_paid
from purchase.related_models.payment_model import Payment, PaymentPurpose
from purchase.related_models.subscription_model import StripeCustomer, Subscription
from purchase.services.subscription_service import (
    AccountClosedError,
    AlreadySubscribedError,
    CheckoutInProgressError,
    NoStripeCustomerError,
    SubscriptionService,
)
from purchase.tasks import cancel_user_subscriptions
from purchase.tests.fake_stripe import FakeStripe, stripe_object
from user.models import User
from user.services.profile_deletion_service import ProfileDeletionService
from user.tests.helpers import create_user
from utils import locking
from utils.test_helpers import AWSMockTransactionTestCase

START = datetime(2026, 12, 1, tzinfo=UTC)
END = datetime(2027, 1, 1, tzinfo=UTC)


class SubscriptionServiceTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.user = create_user()
        self.stripe = FakeStripe()
        self.service = SubscriptionService(client=self.stripe)

    def checkout(self, **fields):
        return self.service.create_checkout_session(
            **{
                "user": self.user,
                "purpose": PaymentPurpose.RECRUITING_PASS,
                "amount": 5000,
                "product_name": "Pass Placeholder",
                "success_url": "https://app.example.test/ok",
                "cancel_url": "https://app.example.test/no",
                **fields,
            }
        )


class CheckoutTests(SubscriptionServiceTestCase):
    def test_creates_a_monthly_subscription_session(self):
        # Act
        url = self.checkout()

        # Assert
        self.assertEqual(url, "https://checkout.stripe.test/cs_1")
        session = self.stripe.sessions[0]
        metadata = {"user_id": str(self.user.id), "purpose": "RECRUITING_PASS"}
        price = session["line_items"][0]["price_data"]
        self.assertEqual(session["mode"], "subscription")
        self.assertEqual(price["unit_amount"], 5000)
        self.assertEqual(price["recurring"], {"interval": "month"})
        self.assertEqual(session["metadata"], metadata)
        self.assertEqual(session["subscription_data"], {"metadata": metadata})

    def test_reuses_the_customer_and_expires_the_earlier_checkout(self):
        # Act
        self.checkout()
        self.checkout()

        # Assert
        self.assertEqual(len(self.stripe.customers), 1)
        self.assertEqual(StripeCustomer.objects.get().user, self.user)
        self.assertEqual(self.stripe.expired, ["cs_1"])

    def test_expires_checkouts_before_looking_for_a_subscription(self):
        # Act
        self.checkout()

        # Assert: the other way round, one paid in between would be missed.
        self.assertEqual(self.stripe.calls, ["list sessions", "list subscriptions"])

    def test_refuses_a_second_live_subscription_stripe_knows_about(self):
        # Arrange: no row of ours yet, as before the first webhook arrives.
        StripeCustomer.objects.create(user=self.user, external_customer_id="cus_1")
        for status in Subscription.LIVE_STATUSES:
            with self.subTest(status=status):
                self.stripe.add_subscription("sub_1", user=self.user, status=status)

                # Act / Assert
                with self.assertRaises(AlreadySubscribedError):
                    self.checkout()
        self.assertEqual(self.stripe.sessions, [])

    def test_allows_subscribing_again_after_one_ended(self):
        # Arrange
        StripeCustomer.objects.create(user=self.user, external_customer_id="cus_1")
        self.stripe.add_subscription("sub_1", user=self.user, status="canceled")

        # Act / Assert
        self.assertTrue(self.checkout())

    def test_refuses_while_another_checkout_is_being_created(self):
        # Arrange
        locking.acquire(locking.name(f"subscription-checkout:{self.user.pk}"))

        # Act / Assert
        with self.assertRaises(CheckoutInProgressError):
            self.checkout()

    def test_releases_the_lock_after_a_failure(self):
        # Arrange
        with (
            patch.object(
                self.stripe.checkout.Session, "create", side_effect=RuntimeError("down")
            ),
            self.assertRaises(RuntimeError),
        ):
            self.checkout()

        # Act / Assert
        self.assertTrue(self.checkout())

    def test_refuses_an_account_closed_since_the_request_began(self):
        for fields in (
            {"is_removed": True},
            {"is_active": False},
            {"is_suspended": True},
            {"probable_spammer": True},
        ):
            with self.subTest(fields=fields):
                # Arrange: ``self.user`` still says it is open.
                closed = {
                    "is_removed": False,
                    "is_active": True,
                    "is_suspended": False,
                    "probable_spammer": False,
                    **fields,
                }
                User.all_objects.filter(pk=self.user.pk).update(**closed)

                # Act / Assert
                with self.assertRaises(AccountClosedError):
                    self.checkout()
        self.assertEqual(self.stripe.customers, [])
        self.assertEqual(self.stripe.sessions, [])

    def test_refuses_a_purpose_that_is_not_sold_as_a_subscription(self):
        # Act / Assert
        with self.assertRaises(ValueError):
            self.checkout(purpose=PaymentPurpose.RSC_PURCHASE)

    def test_portal_opens_for_the_customer(self):
        # Arrange
        self.checkout()

        # Act
        url = self.service.create_portal_session(
            user=self.user, return_url="https://app.example.test/back"
        )

        # Assert
        self.assertEqual(url, "https://billing.stripe.test/p_1")
        self.assertEqual(
            self.stripe.portals,
            [{"customer": "cus_1", "return_url": "https://app.example.test/back"}],
        )

    def test_portal_needs_a_customer(self):
        # Act / Assert
        with self.assertRaises(NoStripeCustomerError):
            self.service.create_portal_session(user=self.user, return_url="x")


class SyncTests(SubscriptionServiceTestCase):
    def test_copies_the_state_stripe_reports(self):
        # Arrange
        self.stripe.add_subscription(
            "sub_1", user=self.user, current_period_end=int(END.timestamp())
        )

        # Act
        subscription = self.service.sync("sub_1")

        # Assert
        self.assertEqual(subscription.user, self.user)
        self.assertEqual(subscription.purpose, PaymentPurpose.RECRUITING_PASS)
        self.assertEqual(subscription.status, "active")
        self.assertEqual(subscription.current_period_end, END)
        self.assertFalse(subscription.cancel_at_period_end)
        self.assertIsNone(subscription.ended_at)

    def test_either_way_of_scheduling_a_cancellation_counts(self):
        for fields in ({"cancel_at_period_end": True}, {"cancel_at": 1_800_000_000}):
            with self.subTest(fields=fields):
                # Arrange
                self.stripe.add_subscription("sub_1", user=self.user, **fields)

                # Act / Assert
                self.assertTrue(self.service.sync("sub_1").cancel_at_period_end)

    def test_ignores_a_subscription_that_is_not_ours(self):
        purpose = "RECRUITING_PASS"
        for metadata in (
            {},
            {"user_id": "someone", "purpose": purpose},
            {"purpose": purpose},
        ):
            with self.subTest(metadata=metadata):
                # Arrange
                self.stripe.add_subscription("sub_1", user=self.user, metadata=metadata)

                # Act / Assert
                self.assertIsNone(self.service.sync("sub_1"))
        self.assertFalse(Subscription.objects.exists())

    def test_leaves_nothing_to_pay_once_it_ends(self):
        # Arrange
        self.stripe.add_subscription("sub_1", user=self.user)
        for status in ("draft", "open", "paid"):
            self.stripe.add_invoice(f"in_{status}", "sub_1", START, END, status=status)
        self.service.sync("sub_1")
        before = (list(self.stripe.held), list(self.stripe.voided))
        self.stripe.subscriptions["sub_1"].update(
            status="canceled", ended_at=int(END.timestamp())
        )

        # Act
        self.service.sync("sub_1")
        self.service.sync("sub_1")

        # Assert: once, not on every later event.
        self.assertEqual(before, ([], []))
        self.assertEqual(self.stripe.held, [("in_draft", False)])
        self.assertEqual(self.stripe.voided, ["in_open"])

    def test_a_failed_void_is_tried_again(self):
        # Arrange
        self.stripe.add_subscription(
            "sub_1", user=self.user, status="canceled", ended_at=1_800_000_000
        )
        self.stripe.add_invoice("in_open", "sub_1", START, END, status="open")
        void = self.stripe.Invoice.void_invoice

        def failing(key):
            raise RuntimeError("down")

        self.stripe.Invoice.void_invoice = failing

        # Act
        with self.assertRaises(RuntimeError):
            self.service.sync("sub_1")
        self.stripe.Invoice.void_invoice = void
        self.service.sync("sub_1")

        # Assert
        self.assertEqual(self.stripe.voided, ["in_open"])


class WebhookTests(SubscriptionServiceTestCase):
    """Stripe's events through the real view and service."""

    def setUp(self):
        super().setUp()
        self.received = []
        subscription_invoice_paid.connect(self._receive, dispatch_uid="test_receiver")
        self.addCleanup(
            subscription_invoice_paid.disconnect, dispatch_uid="test_receiver"
        )
        self.stripe.add_subscription("sub_1", user=self.user)
        self.stripe.add_invoice("in_1", "sub_1", START, END)

    def _receive(self, sender, payment, period_start, period_end, **kwargs):
        self.received.append((payment.external_payment_id, period_start, period_end))

    def deliver(self, kind, **fields):
        event = stripe_object(stripe.Event, type=kind, data={"object": fields})
        with (
            patch("stripe.Webhook.construct_event", return_value=event),
            patch(
                "purchase.views.stripe_webhook_view.SubscriptionService",
                return_value=self.service,
            ),
        ):
            response = self.client.post(
                reverse("stripe_webhook"),
                data=str(event),
                content_type="application/json",
                headers={"Stripe-Signature": "signature"},
            )
        return response.status_code

    def test_a_paid_invoice_is_recorded_and_told_once(self):
        # Act
        statuses = [self.deliver("invoice.paid", id="in_1") for _ in range(2)]

        # Assert
        self.assertEqual(statuses, [200, 200])
        payment = Payment.objects.get()
        self.assertEqual(payment.user, self.user)
        self.assertEqual(payment.purpose, PaymentPurpose.RECRUITING_PASS)
        self.assertEqual((payment.amount, payment.currency), (5000, "USD"))
        self.assertEqual(self.received, [("in_1", START, END)])

    def test_every_renewal_is_recorded(self):
        # Arrange
        self.stripe.add_invoice("in_2", "sub_1", END, END + timedelta(days=31))

        # Act
        self.deliver("invoice.paid", id="in_1")
        self.deliver("invoice.paid", id="in_2")

        # Assert
        self.assertEqual([row[0] for row in self.received], ["in_1", "in_2"])
        self.assertEqual(Payment.objects.count(), 2)

    def test_a_failing_receiver_rolls_the_payment_back_for_stripe_to_retry(self):
        # Arrange
        def failing(sender, **kwargs):
            raise RuntimeError("fulfilment failed")

        subscription_invoice_paid.connect(failing, dispatch_uid="test_failing")

        # Act
        try:
            failed = self.deliver("invoice.paid", id="in_1")
        finally:
            subscription_invoice_paid.disconnect(dispatch_uid="test_failing")
        recorded = Payment.objects.count()
        retried = self.deliver("invoice.paid", id="in_1")

        # Assert
        self.assertEqual((failed, recorded, retried), (500, 0, 200))
        self.assertEqual(Payment.objects.count(), 1)

    def test_ignores_invoices_that_are_not_paid_or_not_ours(self):
        # Arrange
        self.stripe.add_invoice("in_open", "sub_1", START, END, status="open")
        self.stripe.add_invoice("in_single", None, START, END)
        self.stripe.add_subscription("sub_other", user=self.user, metadata={})
        self.stripe.add_invoice("in_other", "sub_other", START, END)

        for key in ("in_open", "in_single", "in_other"):
            with self.subTest(invoice=key):
                # Act / Assert
                self.assertEqual(self.deliver("invoice.paid", id=key), 200)
        self.assertFalse(Payment.objects.exists())

    def test_a_payment_after_the_end_is_recorded_and_reported(self):
        # Arrange
        ended = int(END.timestamp())
        self.stripe.subscriptions["sub_1"].update(status="canceled", ended_at=ended)
        self.stripe.invoices["in_1"]["status_transitions"] = {"paid_at": ended + 60}

        # Act
        with self.assertLogs(
            "purchase.services.subscription_service", level="ERROR"
        ) as logs:
            status = self.deliver("invoice.paid", id="in_1")

        # Assert
        self.assertEqual(status, 200)
        self.assertIn("needs a refund", logs.output[0])
        self.assertEqual(Payment.objects.count(), 1)

    def test_a_proration_is_recorded_without_a_period(self):
        # Arrange
        self.stripe.invoices["in_1"]["lines"]["data"][0]["proration"] = True

        # Act
        self.deliver("invoice.paid", id="in_1")

        # Assert
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(self.received, [])

    def test_a_completed_subscription_checkout_only_syncs(self):
        # Act
        status = self.deliver(
            "checkout.session.completed",
            id="cs_1",
            mode="subscription",
            subscription="sub_1",
            metadata={"user_id": str(self.user.id), "purpose": "RECRUITING_PASS"},
        )

        # Assert
        self.assertEqual(status, 200)
        self.assertEqual(Subscription.objects.get().user, self.user)
        self.assertFalse(Payment.objects.exists())

    def test_a_late_event_does_not_undo_a_cancellation(self):
        # Arrange: cancelled at Stripe before the "updated" event is handled.
        self.stripe.subscriptions["sub_1"].update(
            status="canceled", ended_at=int(END.timestamp())
        )

        # Act
        for kind in ("customer.subscription.deleted", "customer.subscription.updated"):
            self.deliver(kind, id="sub_1", status="active")

        # Assert
        subscription = Subscription.objects.get()
        self.assertEqual(subscription.status, "canceled")
        self.assertEqual(subscription.ended_at, END)

    def test_a_payment_intent_without_our_metadata_is_skipped(self):
        # Arrange: what Stripe sends for a Checkout or a subscription invoice.
        intent = stripe_object(
            stripe.PaymentIntent, id="pi_1", status="succeeded", metadata={}
        )
        with patch("stripe.PaymentIntent.retrieve", return_value=intent):
            # Act
            status = self.deliver("payment_intent.succeeded", id="pi_1")

        # Assert
        self.assertEqual(status, 200)
        self.assertFalse(Payment.objects.exists())


class EndingTests(SubscriptionServiceTestCase):
    def setUp(self):
        super().setUp()
        StripeCustomer.objects.create(user=self.user, external_customer_id="cus_1")
        self.stripe.add_subscription("sub_1", user=self.user)

    def delete_account(self, user=None):
        User.all_objects.filter(pk=(user or self.user).pk).update(
            is_removed=True, is_active=False
        )

    def test_cancel_for_user_ends_live_subscriptions_at_once(self):
        # Arrange: ours does not know of it yet.
        self.stripe.add_subscription("sub_old", user=self.user, status="canceled")

        # Act
        self.service.cancel_for_user(self.user.id)

        # Assert
        self.assertEqual(self.stripe.cancelled, ["sub_1"])
        self.assertEqual(Subscription.objects.get().status, "canceled")

    def test_cancel_for_user_does_nothing_without_a_customer(self):
        # Act
        self.service.cancel_for_user(create_user(email="other@rh.test").id)

        # Assert
        self.assertEqual(self.stripe.cancelled, [])

    def test_cancel_for_user_waits_for_a_checkout_being_created(self):
        # Arrange: the account's first, so its customer is not stored yet.
        StripeCustomer.objects.all().delete()
        create = self.stripe.checkout.Session.create
        attempts = []

        def delete_meanwhile(**kwargs):
            try:
                self.service.cancel_for_user(self.user.id)
            except CheckoutInProgressError:
                attempts.append("refused")
            return create(**kwargs)

        self.stripe.subscriptions.clear()
        self.stripe.checkout.Session.create = delete_meanwhile
        self.checkout()

        # Act: the task's retry, once the checkout is done.
        self.service.cancel_for_user(self.user.id)

        # Assert
        self.assertEqual(attempts, ["refused"])
        self.assertEqual(self.stripe.expired, ["cs_1"])

    def test_a_suspended_account_stops_renewing_but_keeps_its_period(self):
        for field in ("is_suspended", "probable_spammer"):
            with self.subTest(field=field):
                # Arrange
                self.stripe.add_subscription("sub_1", user=self.user)
                self.service.sync("sub_1")
                User.all_objects.filter(pk=self.user.pk).update(
                    is_suspended=field == "is_suspended",
                    probable_spammer=field == "probable_spammer",
                )

                # Act
                self.service.stop_unwanted_renewals()

                # Assert
                subscription = Subscription.objects.get()
                self.assertTrue(subscription.cancel_at_period_end)
                self.assertEqual(subscription.status, "active")

    def test_a_suspended_account_that_has_not_paid_is_ended_at_once(self):
        for scheduled in (False, True):
            with self.subTest(scheduled=scheduled):
                # Arrange: ending it at period end would not stop the retries.
                self.stripe.cancelled.clear()
                self.stripe.add_subscription(
                    "sub_1",
                    user=self.user,
                    status="past_due",
                    cancel_at_period_end=scheduled,
                )
                self.service.sync("sub_1")
                User.all_objects.filter(pk=self.user.pk).update(is_suspended=True)

                # Act
                self.service.stop_unwanted_renewals()

                # Assert
                self.assertEqual(self.stripe.cancelled, ["sub_1"])

    def test_a_row_stripe_already_ended_is_repaired(self):
        # Arrange: the event that said so was lost.
        self.service.sync("sub_1")
        self.stripe.subscriptions["sub_1"].update(
            status="canceled", ended_at=1_700_000_000
        )
        User.all_objects.filter(pk=self.user.pk).update(is_suspended=True)

        # Act
        self.service.stop_unwanted_renewals()

        # Assert
        self.assertEqual(self.stripe.cancelled, [])
        self.assertEqual(Subscription.objects.get().status, "canceled")

    def test_a_deleted_account_missed_on_deletion_is_ended(self):
        # Arrange
        self.service.sync("sub_1")
        User.all_objects.filter(pk=self.user.pk).update(
            is_removed=True, is_active=False
        )

        # Act
        self.service.stop_unwanted_renewals()

        # Assert
        self.assertEqual(self.stripe.cancelled, ["sub_1"])

    def test_a_deleted_accounts_open_checkout_is_expired_by_the_sweep(self):
        # Arrange: no subscription exists yet, here or at Stripe.
        self.stripe.subscriptions.clear()
        self.checkout()
        self.delete_account()

        # Act: the second run has nothing left to do.
        self.service.stop_unwanted_renewals()
        self.service.stop_unwanted_renewals()

        # Assert
        self.assertEqual(self.stripe.expired, ["cs_1"])
        self.assertIsNotNone(StripeCustomer.objects.get().closed_at)

    def test_the_sweep_ends_a_deleted_accounts_unrecorded_subscription(self):
        # Arrange: its webhook never came.
        self.delete_account()

        # Act
        self.service.stop_unwanted_renewals()

        # Assert
        self.assertEqual(self.stripe.cancelled, ["sub_1"])

    def test_a_subscription_recorded_after_closing_is_still_ended(self):
        # Arrange
        self.delete_account()
        self.service.stop_unwanted_renewals()
        self.stripe.add_subscription("sub_late", user=self.user)
        self.service.sync("sub_late")

        # Act
        self.service.stop_unwanted_renewals()

        # Assert
        self.assertEqual(self.stripe.cancelled, ["sub_1", "sub_late"])

    def test_a_failed_cancellation_is_tried_again_by_the_next_sweep(self):
        # Arrange: one failure must not keep other accounts waiting.
        other = create_user(email="other@rh.test")
        StripeCustomer.objects.create(user=other, external_customer_id="cus_2")
        self.stripe.add_subscription("sub_2", user=other, customer="cus_2")
        self.delete_account()
        self.delete_account(other)
        cancel, down = self.stripe.Subscription.cancel, ["sub_1", "sub_2"]

        def flaky(key):
            if down and key == down[0]:
                raise RuntimeError("down")
            cancel(key)

        for broken in ("sub_1", "sub_2"):
            with self.subTest(broken=broken):
                down[:] = [broken]
                self.stripe.cancelled.clear()
                for key in ("sub_1", "sub_2"):
                    self.stripe.subscriptions[key].update(
                        status="active", ended_at=None
                    )
                StripeCustomer.objects.update(closed_at=None)
                Subscription.objects.all().delete()
                self.stripe.Subscription.cancel = flaky

                # Act and assert
                self.service.stop_unwanted_renewals()
                self.assertNotIn(broken, self.stripe.cancelled)
                self.assertEqual(len(self.stripe.cancelled), 1)
                self.assertEqual(
                    StripeCustomer.objects.filter(closed_at__isnull=True).count(), 1
                )
                down.clear()
                self.service.stop_unwanted_renewals()
                self.assertCountEqual(self.stripe.cancelled, ["sub_1", "sub_2"])

    def test_a_restored_account_that_is_deleted_again_is_swept_again(self):
        # Arrange
        self.delete_account()
        self.service.stop_unwanted_renewals()
        User.all_objects.filter(pk=self.user.pk).update(
            is_removed=False, is_active=True
        )
        self.checkout()
        self.assertIsNone(StripeCustomer.objects.get().closed_at)
        self.delete_account()

        # Act
        self.service.stop_unwanted_renewals()

        # Assert
        self.assertEqual(self.stripe.expired, ["cs_1"])

    def test_leaves_accounts_in_good_standing_alone(self):
        # Arrange
        self.service.sync("sub_1")

        # Act
        self.service.stop_unwanted_renewals()

        # Assert
        self.assertEqual(self.stripe.cancelled, [])
        self.assertFalse(Subscription.objects.get().cancel_at_period_end)

    def test_one_failure_does_not_keep_the_rest_from_being_stopped(self):
        # Arrange
        other = create_user(email="other@rh.test")
        self.stripe.add_subscription("sub_2", user=other)
        for key in ("sub_1", "sub_2"):
            self.service.sync(key)
        User.all_objects.filter(pk__in=[self.user.pk, other.pk]).update(
            is_suspended=True
        )
        modify = self.stripe.Subscription.modify

        def flaky(key, **fields):
            if key == "sub_1":
                raise RuntimeError("down")
            modify(key, **fields)

        self.stripe.Subscription.modify = flaky

        # Act
        self.service.stop_unwanted_renewals()

        # Assert
        stopped = Subscription.objects.filter(cancel_at_period_end=True)
        self.assertEqual([row.external_subscription_id for row in stopped], ["sub_2"])


class DeletionTests(AWSMockTransactionTestCase):
    """Deleting an account, with transactions that really commit."""

    def setUp(self):
        super().setUp()
        self.user = create_user()
        patcher = patch.object(cancel_user_subscriptions, "delay")
        self.delay = patcher.start()
        self.addCleanup(patcher.stop)

    def test_queues_the_cancellation_once_committed(self):
        # Act
        with transaction.atomic():
            ProfileDeletionService().delete_user(self.user)
            queued_before_commit = self.delay.called

        # Assert
        self.assertFalse(queued_before_commit)
        self.delay.assert_called_once_with(self.user.pk)

    def test_a_rolled_back_deletion_cancels_nothing(self):
        # Act
        with transaction.atomic():
            ProfileDeletionService().delete_user(self.user)
            transaction.set_rollback(True)

        # Assert
        self.delay.assert_not_called()
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

    def test_a_failure_to_queue_does_not_undo_the_deletion(self):
        # Arrange
        self.delay.side_effect = RuntimeError("broker down")

        # Act
        ProfileDeletionService().delete_user(self.user)

        # Assert
        self.assertFalse(User.objects.filter(pk=self.user.pk).exists())
