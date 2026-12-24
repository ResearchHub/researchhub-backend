from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from mailing_list.services import EmailService
from purchase.models import Balance, FundingPool, Grant, Payment, Purchase
from purchase.related_models.constants.currency import USD
from purchase.related_models.payment_model import PaymentPurpose
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from purchase.related_models.rsc_purchase_fee import RscPurchaseFee
from purchase.services.funding_pool_service import FundingPoolService
from purchase.services.fundraise_service import FundraiseService
from purchase.services.payment_service import PaymentService
from reputation.related_models.bounty_fee import BountyFee
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
)
from user.models import User
from user.tests.helpers import create_user

RSC_AMOUNT = Decimal("100.0")
INTENT_ID = "pi_card_contribution"


class PaymentContributionTests(TestCase):
    """A card payment made for a fundraise or pool contributes exactly once."""

    def setUp(self):
        cache.clear()
        self.emails = MagicMock(spec=EmailService)
        self.service = PaymentService(email_service=self.emails)
        User.objects.create(email="revenue@researchhub.com", username="revenue")
        User.objects.create(
            email="revenue1@researchhub.foundation", username="dao_account"
        )
        create_user(email="bank@researchhub.com")
        self.user = create_user(email="backer@example.com")
        self.owner = create_user(email="owner@example.com")

        RscPurchaseFee.objects.all().delete()
        RscPurchaseFee.objects.create(rh_pct=0.02, dao_pct=0.00)
        BountyFee.objects.all().delete()
        BountyFee.objects.create(rh_pct=0.07, dao_pct=0.00)
        RscExchangeRate.objects.create(rate=0.5, real_rate=0.5, target_currency=USD)

        post = create_post(created_by=self.owner, document_type=GRANT)
        self.grant = Grant.objects.create(
            created_by=self.owner,
            unified_document=post.unified_document,
            amount=Decimal("10000.00"),
            currency="USD",
            description="Desc",
            status=Grant.OPEN,
        )
        self.pool = FundingPool.objects.create(grant=self.grant, created_by=self.owner)

        patcher = patch("stripe.PaymentIntent.retrieve")
        self.retrieve = patcher.start()
        self.addCleanup(patcher.stop)

    def _paid_intent(self, **target):
        self.retrieve.return_value = MagicMock(
            id=INTENT_ID,
            status="succeeded",
            amount=6000,
            currency="usd",
            metadata={
                "user_id": str(self.user.id),
                "purpose": PaymentPurpose.RSC_PURCHASE,
                "locked_rsc_amount": str(RSC_AMOUNT),
                **{key: str(value) for key, value in target.items()},
            },
        )

    def _give_other_credits(self, amount="1000"):
        Balance.objects.create(
            user=self.user,
            content_type=ContentType.objects.get_for_model(User),
            object_id=self.user.id,
            amount=amount,
            is_locked=True,
            lock_type=Balance.LockType.FUNDING_CREDIT,
        )

    def _confirm(self):
        with self.captureOnCommitCallbacks(execute=True):
            return self.service.process_payment_intent_confirmation(INTENT_ID)

    def test_repeated_webhook_contributes_to_pool_once(self):
        # Arrange
        self._give_other_credits()
        self._paid_intent(funding_pool_id=self.pool.id)

        # Act
        self._confirm()
        self._confirm()

        # Assert
        self.pool.refresh_from_db()
        self.assertEqual(self.pool.amount_holding, RSC_AMOUNT)
        self.assertEqual(self.user.get_funding_credits_balance(), Decimal(1000))

    def test_repeated_webhook_contributes_to_fundraise_once(self):
        # Arrange
        post = create_post(created_by=self.owner, document_type=PREREGISTRATION)
        fundraise = FundraiseService().create_fundraise_with_escrow(
            user=self.owner,
            unified_document=post.unified_document,
            goal_amount=Decimal(1000),
        )
        self._give_other_credits()
        self._paid_intent(fundraise_id=fundraise.id)

        # Act
        self._confirm()
        self._confirm()

        # Assert
        fundraise.escrow.refresh_from_db()
        self.assertEqual(fundraise.escrow.amount_holding, RSC_AMOUNT)
        self.assertEqual(self.user.get_funding_credits_balance(), Decimal(1000))

    def test_retry_finishes_a_contribution_that_crashed(self):
        # Arrange
        self._paid_intent(funding_pool_id=self.pool.id)
        with (
            patch.object(
                FundingPoolService, "create_contribution", side_effect=RuntimeError
            ),
            self.assertRaises(RuntimeError),
        ):
            self._confirm()

        # Act
        payment, contribution = self._confirm()

        # Assert
        self.pool.refresh_from_db()
        self.assertEqual(self.pool.amount_holding, RSC_AMOUNT)
        self.assertIsNotNone(contribution)
        self.assertEqual(
            payment.contribution_status, Payment.ContributionStatus.COMPLETED
        )

    def test_failed_contribution_keeps_credits_and_tells_the_payer(self):
        # Arrange
        self.pool.status = FundingPool.CLOSED
        self.pool.save()
        self._paid_intent(funding_pool_id=self.pool.id)

        # Act
        payment, contribution = self._confirm()

        # Assert
        self.assertIsNone(contribution)
        self.assertEqual(payment.contribution_status, Payment.ContributionStatus.FAILED)
        self.assertEqual(self.user.get_funding_credits_balance(), Decimal(107))
        self.emails.send_transactional_email.assert_called_once()
        recipients = self.emails.send_transactional_email.call_args.args[0]
        self.assertEqual(recipients, [self.user.email])

    def test_failed_contribution_is_not_retried_or_emailed_again(self):
        # Arrange
        self.pool.status = FundingPool.CLOSED
        self.pool.save()
        self._paid_intent(funding_pool_id=self.pool.id)
        self._confirm()
        self.pool.status = FundingPool.OPEN
        self.pool.save()

        # Act
        self._confirm()

        # Assert
        self.pool.refresh_from_db()
        self.assertEqual(self.pool.amount_holding, 0)
        self.emails.send_transactional_email.assert_called_once()

    def test_unknown_pool_fails_the_contribution(self):
        # Arrange
        self._paid_intent(funding_pool_id=self.pool.id + 1000)

        # Act
        payment, _ = self._confirm()

        # Assert
        self.assertEqual(payment.contribution_status, Payment.ContributionStatus.FAILED)

    def test_payment_without_a_target_has_no_contribution_status(self):
        # Arrange
        self._paid_intent()

        # Act
        payment, contribution = self._confirm()

        # Assert
        self.assertIsNone(contribution)
        self.assertIsNone(payment.contribution_status)
        self.emails.send_transactional_email.assert_not_called()

    def test_repeat_of_a_payment_made_before_statuses_does_nothing(self):
        # Arrange
        self._give_other_credits()
        self._paid_intent(funding_pool_id=self.pool.id)
        self._confirm()
        Payment.objects.update(contribution_status=None)

        # Act
        self._confirm()

        # Assert
        self.assertEqual(
            Purchase.objects.filter(
                purchase_type=Purchase.FUNDING_POOL_CONTRIBUTION
            ).count(),
            1,
        )

    def test_status_endpoint_reports_the_contribution(self):
        # Arrange
        self.pool.status = FundingPool.CLOSED
        self.pool.save()
        self._paid_intent(funding_pool_id=self.pool.id)
        self._confirm()
        client = APIClient()
        client.force_authenticate(self.user)

        # Act
        response = client.get(f"/api/payment/payment-intent/{INTENT_ID}/status/")

        # Assert
        self.assertEqual(
            response.json(), {"status": "completed", "contribution_status": "FAILED"}
        )
