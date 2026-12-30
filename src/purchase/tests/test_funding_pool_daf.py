from decimal import Decimal
from unittest.mock import Mock

from django.db import IntegrityError, transaction
from django.test import TestCase

from organizations.models import NonprofitFundraiseLink, NonprofitOrg
from purchase.models import (
    EndaomentAccount,
    FundingPool,
    Fundraise,
    Grant,
    GrantApplication,
    RscExchangeRate,
    UsdFundraiseContribution,
)
from purchase.services.funding_pool_service import FundingPoolService
from purchase.services.fundraise_notification_service import (
    FundraiseNotificationService,
)
from purchase.services.fundraise_service import FundraiseService
from reputation.models import BountyFee, Escrow
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import (
    GRANT as GRANT_DOC,
)
from researchhub_document.related_models.constants.document_type import (
    PREREGISTRATION,
)
from user.tests.helpers import create_random_authenticated_user, create_user


class FundingPoolDafTestBase(TestCase):
    """Shared setup: an RFP that accepts DAF gifts, with Endaoment mocked."""

    def setUp(self):
        self.creator = create_random_authenticated_user("daf_pool_creator")
        self.post = create_post(created_by=self.creator, document_type=GRANT_DOC)
        self.grant = Grant.objects.create(
            created_by=self.creator,
            unified_document=self.post.unified_document,
            amount=Decimal("10000.00"),
            currency="USD",
            organization="Test Org",
            description="Test grant",
            status=Grant.OPEN,
            accepts_daf=True,
        )
        self.endaoment_service = Mock()
        self.endaoment_service.transfer_to_researchhub_fund.return_value = {
            "id": "transfer-1"
        }
        self.notification_service = Mock(spec=FundraiseNotificationService)
        self.fundraise_service = FundraiseService(
            endaoment_service=self.endaoment_service,
            fundraise_notification_service=self.notification_service,
        )
        self.service = FundingPoolService(
            fundraise_notification_service=self.notification_service,
            fundraise_service=self.fundraise_service,
        )
        self.pool = self.service.create_pool_for_grant(self.grant)
        self.donor = create_random_authenticated_user("daf_donor")

        BountyFee.objects.create(rh_pct=0.07, dao_pct=0.02)
        RscExchangeRate.objects.create(rate=0.5, real_rate=0.5, target_currency="USD")
        create_user(email="bank@researchhub.com")
        create_user(email="revenue@researchhub.com")

    def _give(self, amount_cents, donor=None, fund_id="fund-1"):
        with self.captureOnCommitCallbacks(execute=True):
            gift = self.service.create_daf_contribution(
                donor or self.donor, self.pool, amount_cents, origin_fund_id=fund_id
            )
        self.pool = FundingPool.objects.get(id=self.pool.id)
        return gift

    def _proposal(self, nonprofit=True):
        applicant = create_random_authenticated_user("daf_applicant")
        proposal = create_post(created_by=applicant, document_type=PREREGISTRATION)
        application = GrantApplication.objects.create(
            grant=self.grant, preregistration_post=proposal, applicant=applicant
        )
        fundraise = FundraiseService().create_fundraise_with_escrow(
            user=applicant,
            unified_document=proposal.unified_document,
            goal_amount=Decimal("20000.00"),
            goal_currency="USD",
        )
        if nonprofit:
            org = NonprofitOrg.objects.create(
                name=f"Nonprofit {fundraise.id}",
                endaoment_org_id=f"org-{fundraise.id}",
            )
            NonprofitFundraiseLink.objects.create(fundraise=fundraise, nonprofit=org)
        return application, fundraise

    def _allocate(self, application, amount_cents):
        with self.captureOnCommitCallbacks(execute=True):
            rows = self.service.distribute_daf(
                self.pool, self.creator, amount_cents, application.id
            )
        self.pool = FundingPool.objects.get(id=self.pool.id)
        return rows


class CreateDafContributionTests(FundingPoolDafTestBase):
    def test_gift_creates_pool_row_with_fee_and_transfer(self):
        # Act
        gift = self._give(10_000_000)

        # Assert
        self.assertEqual(gift.funding_pool_id, self.pool.id)
        self.assertIsNone(gift.fundraise_id)
        self.assertEqual(gift.amount_cents, 10_000_000)
        self.assertEqual(gift.fee_cents, 900_000)
        self.assertEqual(gift.endaoment_transfer_id, "transfer-1")
        self.assertEqual(gift.origin_fund_id, "fund-1")
        self.assertEqual(gift.destination_org_id, "")
        self.assertEqual(gift.status, UsdFundraiseContribution.Status.SUBMITTED)
        self.endaoment_service.transfer_to_researchhub_fund.assert_called_once_with(
            user=self.donor, origin_fund_id="fund-1", amount_cents=10_900_000
        )
        self.notification_service.notify_grant_authors_usd.assert_called_once_with(
            gift.id
        )
        self.assertEqual(self.pool.daf_raised_cents(), 10_000_000)
        self.assertEqual(self.pool.daf_holding_cents(), 10_000_000)
        self.assertEqual(self.pool.amount_holding, Decimal(0))

    def test_gift_via_create_contribution_routes_usd(self):
        # Act
        gift = self.service.create_contribution(
            self.donor, self.pool, Decimal(100), currency="USD", origin_fund_id="f"
        )

        # Assert
        self.assertIsInstance(gift, UsdFundraiseContribution)
        self.assertEqual(gift.amount_cents, 100)
        self.assertEqual(gift.fee_cents, 9)

    def test_errors(self):
        cases = [
            (
                {"currency": "USD", "origin_fund_id": None},
                "origin_fund_id is required for USD contributions",
            ),
            (
                {"currency": "RSC", "origin_fund_id": "fund-1"},
                "origin_fund_id requires USD amount_currency",
            ),
        ]
        for kwargs, message in cases:
            with self.subTest(message=message):
                # Act / Assert
                with self.assertRaises(ValueError) as ctx:
                    self.service.create_contribution(
                        self.donor, self.pool, Decimal(1000), **kwargs
                    )
                self.assertEqual(str(ctx.exception), message)

    def test_amount_limits(self):
        for amount in (99, 100_000_001, Decimal("150.5")):
            with self.subTest(amount=amount):
                # Act / Assert
                with self.assertRaises(ValueError) as ctx:
                    self.service.create_daf_contribution(
                        self.donor, self.pool, amount, origin_fund_id="fund-1"
                    )
                self.assertTrue(str(ctx.exception).startswith("Invalid amount"))
        self.endaoment_service.transfer_to_researchhub_fund.assert_not_called()

    def test_toggle_off_refuses(self):
        # Arrange
        self.grant.accepts_daf = False
        self.grant.save()

        # Act / Assert
        with self.assertRaises(ValueError) as ctx:
            self.service.create_daf_contribution(
                self.donor, self.pool, 1000, origin_fund_id="fund-1"
            )
        self.assertEqual(
            str(ctx.exception),
            "This funding pool does not accept donor-advised fund gifts",
        )
        self.endaoment_service.transfer_to_researchhub_fund.assert_not_called()

    def test_award_rfp_refuses_even_with_toggle_on(self):
        # Arrange
        self.grant.funding_mechanism = Grant.AWARD
        self.grant.save()

        # Act / Assert
        with self.assertRaises(ValueError):
            self.service.create_daf_contribution(
                self.donor, self.pool, 1000, origin_fund_id="fund-1"
            )
        self.assertFalse(FundingPool.objects.get(id=self.pool.id).accepts_daf)

    def test_closed_pool_refuses(self):
        # Arrange
        self.pool.status = FundingPool.CLOSED
        self.pool.save()

        # Act / Assert
        with self.assertRaises(ValueError) as ctx:
            self.service.create_contribution(
                self.donor, self.pool, 1000, currency="USD", origin_fund_id="f"
            )
        self.assertEqual(str(ctx.exception), "Funding pool is not open")

    def test_endaoment_failures_create_nothing(self):
        cases = [
            (EndaomentAccount.DoesNotExist(), "Endaoment account not connected"),
            (RuntimeError("boom"), "Failed to submit Endaoment grant"),
        ]
        for error, message in cases:
            with self.subTest(message=message):
                # Arrange
                self.endaoment_service.transfer_to_researchhub_fund.side_effect = error

                # Act / Assert
                with self.assertRaises(ValueError) as ctx:
                    self.service.create_daf_contribution(
                        self.donor, self.pool, 1000, origin_fund_id="fund-1"
                    )
                self.assertEqual(str(ctx.exception), message)
                self.assertFalse(UsdFundraiseContribution.objects.exists())
                self.notification_service.notify_grant_authors_usd.assert_not_called()

    def test_gift_creates_no_purchase_or_balance(self):
        # Act
        self._give(5000)

        # Assert
        self.assertFalse(self.pool.purchases.exists())
        self.assertFalse(self.donor.balances.exists())

    def test_row_must_target_exactly_one_of_fundraise_or_pool(self):
        # Arrange
        _application, fundraise = self._proposal()

        # Act / Assert
        for kwargs in ({}, {"fundraise": fundraise, "funding_pool": self.pool}):
            with (
                self.subTest(kwargs=list(kwargs)),
                self.assertRaises(IntegrityError),
                transaction.atomic(),
            ):
                UsdFundraiseContribution.objects.create(
                    user=self.donor,
                    amount_cents=100,
                    origin_fund_id="f",
                    destination_org_id="",
                    **kwargs,
                )


class DistributeDafTests(FundingPoolDafTestBase):
    def test_one_gift(self):
        # Arrange
        gift = self._give(10_000_000)
        application, fundraise = self._proposal()

        # Act
        rows = self._allocate(application, 2_000_000)

        # Assert
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.fundraise_id, fundraise.id)
        self.assertIsNone(row.funding_pool_id)
        self.assertEqual(row.source_contribution_id, gift.id)
        self.assertEqual(row.user_id, self.donor.id)
        self.assertEqual(row.distributed_by_id, self.creator.id)
        self.assertEqual(row.amount_cents, 2_000_000)
        self.assertEqual(row.fee_cents, 0)
        self.assertEqual(row.origin_fund_id, "fund-1")
        self.assertEqual(row.endaoment_transfer_id, "transfer-1")
        self.assertEqual(row.destination_org_id, f"org-{fundraise.id}")
        self.assertEqual(self.pool.daf_distributed_cents(), 2_000_000)
        self.assertEqual(self.pool.daf_holding_cents(), 8_000_000)
        self.notification_service.notify_daf_allocation.assert_called_once_with(
            [row.id]
        )
        self.assertEqual(
            self.endaoment_service.transfer_to_researchhub_fund.call_count, 1
        )

    def test_two_gifts_oldest_first(self):
        # Arrange
        other = create_random_authenticated_user("daf_donor_2")
        first = self._give(1000)
        second = self._give(5000, donor=other, fund_id="fund-2")
        application, _fundraise = self._proposal()

        # Act
        rows = self._allocate(application, 3000)

        # Assert
        self.assertEqual(
            [(r.source_contribution_id, r.amount_cents, r.user_id) for r in rows],
            [(first.id, 1000, self.donor.id), (second.id, 2000, other.id)],
        )
        self.assertEqual(rows[1].origin_fund_id, "fund-2")

        # Act
        application_2, _ = self._proposal()
        rows_2 = self._allocate(application_2, 3000)

        # Assert
        self.assertEqual(
            [(r.source_contribution_id, r.amount_cents) for r in rows_2],
            [(second.id, 3000)],
        )
        self.assertEqual(self.pool.daf_holding_cents(), 0)

    def test_rejections(self):
        # Arrange
        self._give(5000)
        nonprofit_app, _nonprofit_fundraise = self._proposal()
        plain_app, _ = self._proposal(nonprofit=False)
        closed_app, closed_fundraise = self._proposal()
        closed_fundraise.status = Fundraise.CLOSED
        closed_fundraise.save()

        cases = [
            (plain_app, 1000, "Proposal is not linked to a nonprofit"),
            (nonprofit_app, 5001, "Insufficient donor-advised fund balance"),
            (closed_app, 1000, "Fundraise is not open"),
            (nonprofit_app, 50, "Invalid amount. Minimum is $1.00"),
        ]
        for application, amount, message in cases:
            with self.subTest(message=message):
                # Act / Assert
                with self.assertRaises(ValueError) as ctx:
                    self.service.distribute_daf(
                        self.pool, self.creator, amount, application.id
                    )
                self.assertEqual(str(ctx.exception), message)
        self.assertFalse(UsdFundraiseContribution.objects.allocations().exists())

    def test_close_returns_dollars_to_pool(self):
        # Arrange
        self._give(5000)
        application, fundraise = self._proposal()
        self._allocate(application, 3000)
        self.assertEqual(self.pool.daf_holding_cents(), 2000)

        # Act
        closed = self.fundraise_service.close_fundraise(fundraise)

        # Assert
        self.assertTrue(closed)
        pool = FundingPool.objects.get(id=self.pool.id)
        self.assertEqual(pool.daf_distributed_cents(), 0)
        self.assertEqual(pool.daf_holding_cents(), 5000)
        self.assertEqual(pool.daf_raised_cents(), 5000)
        allocation = UsdFundraiseContribution.objects.allocations().get()
        self.assertTrue(allocation.is_refunded)
        self.assertEqual(
            allocation.status, UsdFundraiseContribution.Status.RETURNED_TO_POOL
        )

    def test_daf_only_proposal_completes(self):
        # Arrange
        self._give(5000)
        application, fundraise = self._proposal()
        self._allocate(application, 5000)

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            self.fundraise_service.complete_fundraise(fundraise)

        # Assert
        fundraise.refresh_from_db()
        self.assertEqual(fundraise.status, Fundraise.COMPLETED)
        self.assertEqual(fundraise.escrow.status, Escrow.PAID)
        self.assertEqual(fundraise.escrow.amount_paid, Decimal(0))

    def test_complete_without_any_funds_still_refuses(self):
        # Arrange
        _application, fundraise = self._proposal()

        # Act / Assert
        with self.assertRaises(ValueError):
            self.fundraise_service.complete_fundraise(fundraise)


class DafNotificationTests(FundingPoolDafTestBase):
    """Real FundraiseNotificationService with mocked delivery."""

    def setUp(self):
        super().setUp()
        self.emails = Mock()
        self.notifications = Mock()
        self.real_notifier = FundraiseNotificationService(
            notification_service=self.notifications, email_service=self.emails
        )

    def test_gift_notifies_rfp_creator_and_sends_dollar_receipt(self):
        # Arrange
        gift = self._give(10_000)

        # Act
        self.real_notifier.notify_grant_authors_usd(gift.id)

        # Assert
        recipients = [
            call.kwargs["recipient"] for call in self.notifications.try_send.mock_calls
        ]
        self.assertEqual(recipients, [self.creator])
        self.emails.send_transactional_email.assert_called_once()
        args = self.emails.send_transactional_email.call_args.args
        self.assertEqual(args[0], [self.donor.email])
        self.assertIn("$100", args[1])
        self.assertIn("via your donor-advised fund", args[1])
        self.assertNotIn("tax", args[1].lower())

    def test_contribution_authors_handles_gift_row(self):
        # Arrange
        gift = self._give(10_000)

        # Act
        self.real_notifier.notify_contribution_authors(gift.id, "USD")

        # Assert
        self.emails.send_transactional_email.assert_called_once()

    def test_allocation_notifies_proposal_authors_without_receipt(self):
        # Arrange
        self._give(10_000)
        application, _fundraise = self._proposal()
        rows = self._allocate(application, 5000)

        # Act
        self.real_notifier.notify_daf_allocation([row.id for row in rows])

        # Assert
        recipients = [
            call.kwargs["recipient"] for call in self.notifications.try_send.mock_calls
        ]
        self.assertEqual(recipients, [application.applicant])
        self.emails.send_message_email.assert_called_once()
        self.emails.send_transactional_email.assert_not_called()
