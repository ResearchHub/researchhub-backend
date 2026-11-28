from unittest.mock import patch

from django.test import TestCase

from purchase.events import checkout_payment_recorded
from purchase.related_models.payment_model import Payment, PaymentPurpose
from purchase.services.payment_service import PaymentService
from user.tests.helpers import create_user


def _session(user, payment_intent="pi_external_1"):
    return {
        "id": f"cs_{payment_intent}",
        "amount_total": 5000,
        "currency": "usd",
        "payment_intent": payment_intent,
        "metadata": {"user_id": str(user.id), "purpose": "RECRUITING_PASS"},
    }


class ExternallyFulfilledPaymentTests(TestCase):
    def setUp(self):
        self.service = PaymentService()
        self.user = create_user()
        self.received = []

        def receiver(sender, payment, checkout_session, **kwargs):
            self.received.append((payment.id, checkout_session["id"]))

        self.receiver = receiver
        checkout_payment_recorded.connect(receiver, dispatch_uid="test_receiver")

    def tearDown(self):
        checkout_payment_recorded.disconnect(dispatch_uid="test_receiver")

    def test_records_the_payment_and_sends_the_event_once(self):
        # Act
        first = self.service.insert_payment_from_checkout_session(_session(self.user))
        second = self.service.insert_payment_from_checkout_session(_session(self.user))

        # Assert
        self.assertEqual(first.id, second.id)
        self.assertEqual(first.purpose, PaymentPurpose.RECRUITING_PASS)
        self.assertEqual(first.amount, 5000)
        self.assertEqual(first.currency, "USD")
        self.assertEqual(first.user, self.user)
        self.assertEqual(self.received, [(first.id, "cs_pi_external_1")])

    def test_a_failing_receiver_rolls_the_payment_back(self):
        # Arrange
        def failing(sender, **kwargs):
            raise RuntimeError("fulfilment failed")

        checkout_payment_recorded.connect(failing, dispatch_uid="test_failing")

        # Act
        try:
            with self.assertRaises(RuntimeError):
                self.service.insert_payment_from_checkout_session(_session(self.user))
        finally:
            checkout_payment_recorded.disconnect(dispatch_uid="test_failing")

        # Assert
        self.assertFalse(Payment.objects.filter(user=self.user).exists())

    @patch("stripe.checkout.Session.create")
    def test_creates_a_checkout_session_for_a_recruiting_pass(self, create):
        # Arrange
        create.return_value = {"id": "cs_1", "url": "https://checkout.stripe.test/1"}

        # Act
        result = self.service.create_checkout_session(
            user_id=self.user.id,
            purpose=PaymentPurpose.RECRUITING_PASS,
            amount=5000,
            success_url="https://app.example.test/ok",
            cancel_url="https://app.example.test/no",
            product_name="Pass Placeholder",
        )

        # Assert
        self.assertEqual(
            result, {"id": "cs_1", "url": "https://checkout.stripe.test/1"}
        )
        kwargs = create.call_args.kwargs
        self.assertEqual(
            kwargs["line_items"][0]["price_data"]["product_data"]["name"],
            "Pass Placeholder",
        )
        self.assertEqual(
            kwargs["metadata"],
            {"user_id": str(self.user.id), "purpose": PaymentPurpose.RECRUITING_PASS},
        )

    def test_refuses_a_checkout_session_for_an_apc(self):
        # Act / Assert
        with self.assertRaises(ValueError):
            self.service.create_checkout_session(
                user_id=self.user.id, purpose=PaymentPurpose.APC, amount=100
            )
