from decimal import Decimal
from unittest.mock import patch

import stripe
from django.contrib.contenttypes.models import ContentType
from django.db import OperationalError
from django.test import Client
from django.urls import reverse

from purchase.models import Balance, FundingPool, Grant, RscExchangeRate
from purchase.related_models.constants.currency import USD
from purchase.related_models.payment_model import Payment, PaymentPurpose
from purchase.related_models.rsc_purchase_fee import RscPurchaseFee
from purchase.services.fundraise_service import FundraiseService
from purchase.tests.fake_stripe import stripe_object
from reputation.models import BountyFee, Distribution
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
)
from user.tests.helpers import create_random_default_user, create_user
from utils.test_helpers import AWSMockTransactionTestCase, run_concurrently


class PaymentContributionTests(AWSMockTransactionTestCase):
    """
    Stripe may deliver ``payment_intent.succeeded`` more than once.

    The payer holds 500 RSC of other funding credits, which a repeated contribution
    would spend.
    """

    def setUp(self):
        super().setUp()
        RscPurchaseFee.objects.create(rh_pct=0.02, dao_pct=0)
        BountyFee.objects.create(rh_pct=0.07, dao_pct=0)
        RscExchangeRate.objects.create(rate=0.5, real_rate=0.5, target_currency=USD)
        create_user(email="bank@researchhub.com")
        create_user(email="revenue@researchhub.com")

        self.creator = create_random_default_user("creator")
        self.payer = create_random_default_user("payer")
        Balance.objects.create(
            user=self.payer,
            amount=500,
            content_type=ContentType.objects.get_for_model(Distribution),
            is_locked=True,
            lock_type=Balance.LockType.FUNDING_CREDIT,
        )
        self.enterContext(
            patch(
                "stripe.Webhook.construct_event",
                return_value=stripe_object(
                    stripe.Event,
                    type="payment_intent.succeeded",
                    data={"object": {"id": "pi_1"}},
                ),
            )
        )

    def _create_pool(self):
        post = create_post(created_by=self.creator, document_type=GRANT)
        grant = Grant.objects.create(
            created_by=self.creator,
            unified_document=post.unified_document,
            amount=10000,
            currency=USD,
            status=Grant.OPEN,
        )
        return FundingPool.objects.create(grant=grant, created_by=self.creator)

    def _create_fundraise(self):
        post = create_post(created_by=self.creator, document_type=PREREGISTRATION)
        return FundraiseService().create_fundraise_with_escrow(
            self.creator, post.unified_document, Decimal(1000)
        )

    def _pay_100_rsc_for(self, **target):
        """Make Stripe hold a paid intent for ``target``."""
        self.enterContext(
            patch(
                "stripe.PaymentIntent.retrieve",
                return_value=stripe_object(
                    stripe.PaymentIntent,
                    id="pi_1",
                    status="succeeded",
                    amount=5500,
                    currency="usd",
                    metadata={
                        "user_id": str(self.payer.id),
                        "purpose": PaymentPurpose.RSC_PURCHASE,
                        "locked_rsc_amount": "100",
                        **{key: str(value) for key, value in target.items()},
                    },
                ),
            )
        )

    def _deliver(self):
        return (
            Client()
            .post(
                reverse("stripe_webhook"),
                data={},
                content_type="application/json",
                headers={"Stripe-Signature": "valid-signature"},
            )
            .status_code
        )

    def _assert_contributed_once(self, holder):
        holder.refresh_from_db()
        self.assertEqual(holder.amount_holding, 100)
        self.assertEqual(self.payer.get_locked_balance(), 500)
        self.assertEqual(Payment.objects.count(), 1)

    def test_a_repeated_delivery_contributes_once(self):
        # Arrange
        pool = self._create_pool()
        self._pay_100_rsc_for(funding_pool_id=pool.id)

        # Act
        statuses = [self._deliver() for _ in range(3)]

        # Assert
        self.assertEqual(statuses, [200, 200, 200])
        self._assert_contributed_once(pool)

    def test_a_retry_after_a_failed_contribution_contributes_once(self):
        # Arrange: the first delivery credits the payer, then fails to contribute.
        fundraise = self._create_fundraise()
        self._pay_100_rsc_for(fundraise_id=fundraise.id)
        with patch.object(
            FundraiseService, "create_contribution", side_effect=OperationalError
        ):
            failed_status = self._deliver()

        # Act
        statuses = [self._deliver() for _ in range(2)]

        # Assert
        self.assertEqual([failed_status, *statuses], [500, 200, 200])
        self._assert_contributed_once(fundraise.escrow)

    def test_simultaneous_first_deliveries_contribute_once(self):
        # Arrange
        pool = self._create_pool()
        self._pay_100_rsc_for(funding_pool_id=pool.id)

        # Act
        statuses = run_concurrently(self._deliver, self._deliver)

        # Assert
        self.assertEqual(statuses, [200, 200])
        self._assert_contributed_once(pool)
