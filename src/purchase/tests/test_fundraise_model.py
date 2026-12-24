from decimal import Decimal
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.db.models import Q, Sum
from django.db.models.functions import Coalesce
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from organizations.models import NonprofitFundraiseLink, NonprofitOrg
from purchase.models import Fundraise, Purchase
from purchase.related_models.constants.currency import ETHER, RSC, USD
from purchase.related_models.usd_fundraise_contribution_model import (
    UsdFundraiseContribution,
)
from purchase.services.fundraise_service import FundraiseService
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import PREREGISTRATION
from user.tests.helpers import create_random_authenticated_user


class GetAmountRaisedTests(TestCase):
    """Tests for Fundraise.get_amount_raised() method."""

    def setUp(self):
        self.user = create_random_authenticated_user("fundraise_user", moderator=True)
        self.contributor = create_random_authenticated_user("contributor")

        # Create a post
        self.post = create_post(created_by=self.user, document_type=PREREGISTRATION)

        # Set up service
        self.fundraise_service = FundraiseService()

        # Create a fundraise
        self.fundraise = self.fundraise_service.create_fundraise_with_escrow(
            user=self.user,
            unified_document=self.post.unified_document,
            goal_amount=1000,
            goal_currency="USD",
            status=Fundraise.OPEN,
        )

    def _create_usd_contribution(self, fundraise, user, amount_cents):
        """Helper method to create a USD contribution."""
        return UsdFundraiseContribution.objects.create(
            user=user,
            fundraise=fundraise,
            amount_cents=amount_cents,
            fee_cents=int(amount_cents * 0.09),
        )

    @patch("purchase.related_models.rsc_exchange_rate_model.RscExchangeRate.get_latest")
    def test_get_amount_raised_usd_only(self, mock_exchange_rate):
        """
        Test get_amount_raised returns correct USD amount from USD contributions only.
        """
        mock_exchange_rate.return_value = 0.01  # 1 RSC = $0.01

        # Create USD contributions totaling $150 (15000 cents)
        self._create_usd_contribution(self.fundraise, self.contributor, 10000)  # $100
        self._create_usd_contribution(self.fundraise, self.contributor, 5000)  # $50

        amount = self.fundraise.get_amount_raised(currency=USD)

        self.assertEqual(amount, 150.0)

    @patch("purchase.related_models.rsc_exchange_rate_model.RscExchangeRate.get_latest")
    def test_get_amount_raised_rsc_only(self, mock_exchange_rate):
        """Test get_amount_raised returns correct amount from RSC (escrow) only."""
        mock_exchange_rate.return_value = 0.01  # 1 RSC = $0.01

        # Add RSC to escrow (no USD contributions)
        self.fundraise.escrow.amount_holding = 500
        self.fundraise.escrow.save()

        amount_usd = self.fundraise.get_amount_raised(currency=USD)
        amount_rsc = self.fundraise.get_amount_raised(currency=RSC)

        # 500 RSC * $0.01 = $5
        self.assertEqual(amount_usd, 5.0)
        # RSC amount should be the escrow amount
        self.assertEqual(amount_rsc, 500.0)

    @patch("purchase.related_models.rsc_exchange_rate_model.RscExchangeRate.get_latest")
    def test_get_amount_raised_combined_rsc_and_usd(self, mock_exchange_rate):
        """Test get_amount_raised combines RSC and USD contributions correctly."""
        mock_exchange_rate.return_value = 0.01  # 1 RSC = $0.01

        # Add RSC to escrow
        self.fundraise.escrow.amount_holding = 1000  # 1000 RSC = $10
        self.fundraise.escrow.save()

        # Add USD contributions
        self._create_usd_contribution(self.fundraise, self.contributor, 5000)  # $50

        amount_usd = self.fundraise.get_amount_raised(currency=USD)

        # $10 (from RSC) + $50 (from USD) = $60
        self.assertEqual(amount_usd, 60.0)

    @patch("purchase.related_models.rsc_exchange_rate_model.RscExchangeRate.get_latest")
    def test_get_amount_raised_in_rsc_currency(self, mock_exchange_rate):
        """Test get_amount_raised returns correct RSC amount with USD contributions."""
        mock_exchange_rate.return_value = 0.01  # 1 RSC = $0.01

        # Add RSC to escrow
        self.fundraise.escrow.amount_holding = 1000
        self.fundraise.escrow.save()

        # Add USD contributions ($50 = 5000 RSC at $0.01/RSC)
        self._create_usd_contribution(self.fundraise, self.contributor, 5000)  # $50

        amount_rsc = self.fundraise.get_amount_raised(currency=RSC)

        # 1000 RSC + 5000 RSC (from $50) = 6000 RSC
        self.assertEqual(amount_rsc, 6000.0)

    @patch("purchase.related_models.rsc_exchange_rate_model.RscExchangeRate.get_latest")
    def test_get_amount_raised_no_contributions(self, mock_exchange_rate):
        """Test get_amount_raised returns 0 when there are no contributions."""
        mock_exchange_rate.return_value = 0.01

        amount = self.fundraise.get_amount_raised(currency=USD)

        self.assertEqual(amount, 0.0)

    @patch("purchase.related_models.rsc_exchange_rate_model.RscExchangeRate.get_latest")
    def test_get_amount_raised_multiple_usd_contributors(self, mock_exchange_rate):
        """Test get_amount_raised sums contributions from multiple users."""
        mock_exchange_rate.return_value = 0.01

        contributor2 = create_random_authenticated_user("contributor2")
        contributor3 = create_random_authenticated_user("contributor3")

        self._create_usd_contribution(self.fundraise, self.contributor, 10000)  # $100
        self._create_usd_contribution(self.fundraise, contributor2, 5000)  # $50
        self._create_usd_contribution(self.fundraise, contributor3, 2500)  # $25

        amount = self.fundraise.get_amount_raised(currency=USD)

        self.assertEqual(amount, 175.0)

    @patch(
        "purchase.related_models.fundraise_model.RscExchangeRate.rsc_to_eth",
        return_value=0.0005,
    )
    @patch("purchase.related_models.rsc_exchange_rate_model.RscExchangeRate.get_latest")
    def test_get_amount_raised_in_ether_currency(
        self, mock_exchange_rate, mock_rsc_to_eth
    ):
        """Test get_amount_raised returns correct ETHER amount."""
        mock_exchange_rate.return_value = 0.01  # 1 RSC = $0.01

        # Add RSC to escrow
        self.fundraise.escrow.amount_holding = 1000
        self.fundraise.escrow.save()

        # Add USD contributions
        self._create_usd_contribution(self.fundraise, self.contributor, 5000)  # $50

        amount_eth = self.fundraise.get_amount_raised(currency=ETHER)

        # The method converts both RSC and USD to ETH
        # We're mocking rsc_to_eth to return 0.0005, and it gets called twice
        self.assertEqual(amount_eth, 0.001)

    def test_get_amount_raised_invalid_currency(self):
        """Test get_amount_raised raises ValueError for invalid currency."""
        with self.assertRaises(ValueError) as context:
            self.fundraise.get_amount_raised(currency="INVALID")

        self.assertEqual(str(context.exception), "Invalid currency")

    @patch("purchase.related_models.rsc_exchange_rate_model.RscExchangeRate.get_latest")
    def test_get_amount_raised_excludes_refunded_contributions(
        self, mock_exchange_rate
    ):
        """
        Test get_amount_raised excludes refunded USD contributions after fundraise
        is closed.
        """
        mock_exchange_rate.return_value = 0.01

        # Create USD contribution
        self._create_usd_contribution(self.fundraise, self.contributor, 10000)  # $100

        # Verify amount before refund
        amount_before = self.fundraise.get_amount_raised(currency=USD)
        self.assertEqual(amount_before, 100.0)

        # Close the fundraise (refunds all contributions)
        self.fundraise_service.close_fundraise(self.fundraise)
        self.fundraise.refresh_from_db()

        amount_after = self.fundraise.get_amount_raised(currency=USD)

        # Should be 0 after all contributions are refunded
        self.assertEqual(amount_after, 0.0)

    @patch("purchase.related_models.rsc_exchange_rate_model.RscExchangeRate.get_latest")
    def test_get_amount_raised_uses_annotated_usd_contributions(
        self, mock_exchange_rate
    ):
        # Arrange
        mock_exchange_rate.return_value = 0.01
        self._create_usd_contribution(self.fundraise, self.contributor, 10000)
        self.fundraise.escrow.amount_holding = 200
        self.fundraise.escrow.save()

        annotated = (
            Fundraise.objects.select_related("escrow")
            .annotate(
                annotated_usd_contributions_cents=Coalesce(
                    Sum(
                        "usd_contributions__amount_cents",
                        filter=Q(usd_contributions__is_refunded=False),
                    ),
                    0,
                ),
            )
            .get(pk=self.fundraise.pk)
        )

        # Act / Assert: matches live calculation without contribution queries
        with CaptureQueriesContext(connection) as ctx:
            amount_usd = annotated.get_amount_raised(currency=USD)
            amount_rsc = annotated.get_amount_raised(currency=RSC)

        self.assertEqual(amount_usd, 102.0)  # $100 USD + 200 RSC * $0.01
        self.assertEqual(amount_rsc, 10200.0)  # 200 RSC + ($100 / $0.01)
        self.assertFalse(
            any(
                "usd_fundraise_contribution" in q["sql"].lower()
                for q in ctx.captured_queries
            )
        )

    @patch("purchase.related_models.rsc_exchange_rate_model.RscExchangeRate.get_latest")
    def test_has_met_goal_when_float_product_is_short_of_the_goal(
        self, mock_exchange_rate
    ):
        """0.70 RSC at $0.10 is $0.07. The float product is just under 0.07."""
        # Arrange
        mock_exchange_rate.return_value = 0.1
        self.fundraise.goal_amount = Decimal("0.07")
        self.fundraise.save(update_fields=["goal_amount"])
        self.fundraise.escrow.amount_holding = Decimal("0.70")
        self.fundraise.escrow.save(update_fields=["amount_holding"])

        # Act / Assert
        self.assertLess(float(Decimal("0.70")) * 0.1, float(Decimal("0.07")))
        self.assertTrue(self.fundraise.has_met_goal())

    @patch("purchase.related_models.rsc_exchange_rate_model.RscExchangeRate.get_latest")
    def test_has_met_goal_is_false_below_goal(self, mock_exchange_rate):
        # Arrange
        mock_exchange_rate.return_value = 0.1
        self.fundraise.goal_amount = Decimal("0.07")
        self.fundraise.save(update_fields=["goal_amount"])
        self.fundraise.escrow.amount_holding = Decimal("0.60")
        self.fundraise.escrow.save(update_fields=["amount_holding"])

        # Act / Assert
        self.assertFalse(self.fundraise.has_met_goal())


class GetContributorsSummaryTests(TestCase):
    def setUp(self):
        self.user = create_random_authenticated_user("summary_owner", moderator=True)
        post = create_post(created_by=self.user, document_type=PREREGISTRATION)
        self.fundraise = FundraiseService().create_fundraise_with_escrow(
            user=self.user,
            unified_document=post.unified_document,
            goal_amount=1000,
            goal_currency="USD",
            status=Fundraise.OPEN,
        )

    def _give_rsc(self, user, amount):
        Purchase.objects.create(
            user=user,
            item=self.fundraise,
            purchase_type=Purchase.FUNDRAISE_CONTRIBUTION,
            purchase_method=Purchase.OFF_CHAIN,
            amount=amount,
        )

    @patch("purchase.related_models.rsc_exchange_rate_model.RscExchangeRate.get_latest")
    def test_ranks_contributors_with_one_rate_read(self, mock_get_latest):
        # Arrange
        mock_get_latest.return_value = 0.5
        small = create_random_authenticated_user("summary_small")
        large = create_random_authenticated_user("summary_large")
        self._give_rsc(small, "10")
        self._give_rsc(small, "10")
        self._give_rsc(large, "100")
        UsdFundraiseContribution.objects.create(
            user=small, fundraise=self.fundraise, amount_cents=500, fee_cents=45
        )

        # Act
        summary = self.fundraise.get_contributors_summary()

        # Assert
        self.assertEqual(summary.total, 2)
        self.assertEqual([entry.user for entry in summary.top], [large, small])
        self.assertEqual(summary.top[1].total_rsc, 20)
        self.assertEqual(summary.top[1].total_rsc_usd_snapshot, 10)
        self.assertEqual(summary.top[1].total_usd, 5)
        mock_get_latest.assert_called_once()


class FundraiseNonprofitOrgTests(TestCase):
    def setUp(self):
        self.user = create_random_authenticated_user(
            "fundraise_nonprofit", moderator=True
        )
        self.post = create_post(created_by=self.user, document_type=PREREGISTRATION)
        self.fundraise_service = FundraiseService()
        self.fundraise = self.fundraise_service.create_fundraise_with_escrow(
            user=self.user,
            unified_document=self.post.unified_document,
            goal_amount=1000,
            goal_currency="USD",
            status=Fundraise.OPEN,
        )
        self.nonprofit = NonprofitOrg.objects.create(
            name="Test Nonprofit", endaoment_org_id="12345"
        )

    def test_get_nonprofit_org_no_link(self):
        # Act
        nonprofit = self.fundraise.get_nonprofit_org()
        # Assert
        self.assertIsNone(nonprofit)

    def test_get_nonprofit_org_with_link(self):
        # Act
        NonprofitFundraiseLink.objects.create(
            nonprofit=self.nonprofit, fundraise=self.fundraise
        )

        # Assert
        nonprofit = self.fundraise.get_nonprofit_org()
        self.assertEqual(nonprofit, self.nonprofit)


class RefundedRscContributionTests(TestCase):
    def setUp(self):
        self.user = create_random_authenticated_user("refund_owner", moderator=True)
        self.contributor = create_random_authenticated_user("refund_contributor")
        self.post = create_post(created_by=self.user, document_type=PREREGISTRATION)
        self.fundraise = FundraiseService().create_fundraise_with_escrow(
            user=self.user,
            unified_document=self.post.unified_document,
            goal_amount=1000,
            goal_currency="USD",
            status=Fundraise.OPEN,
        )
        self.paid = self._create_purchase("100", Purchase.PAID)
        self.refunded = self._create_purchase("40", Purchase.REFUNDED)

    def _create_purchase(self, amount, paid_status):
        return Purchase.objects.create(
            user=self.contributor,
            content_type=ContentType.objects.get_for_model(Fundraise),
            object_id=self.fundraise.id,
            purchase_method=Purchase.OFF_CHAIN,
            purchase_type=Purchase.FUNDRAISE_CONTRIBUTION,
            paid_status=paid_status,
            amount=amount,
            rsc_usd_rate=0.5,
        )

    @patch("purchase.related_models.rsc_exchange_rate_model.RscExchangeRate.get_latest")
    def test_contributors_summary_excludes_refunded_purchases(self, mock_exchange_rate):
        # Arrange
        mock_exchange_rate.return_value = 0.5

        # Act
        summary = self.fundraise.get_contributors_summary()

        # Assert
        self.assertEqual(summary.total, 1)
        self.assertEqual(summary.top[0].total_rsc, 100)
        self.assertEqual(len(summary.top[0].contributions), 1)

    def test_funding_contributions_excludes_refunded_purchases(self):
        # Act
        contributions = Purchase.objects.funding_contributions()

        # Assert
        self.assertQuerySetEqual(contributions, [self.paid])
