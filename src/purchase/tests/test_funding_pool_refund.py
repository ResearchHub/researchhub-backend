from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APITestCase

from purchase.models import (
    Balance,
    FundingPool,
    Grant,
    GrantApplication,
    RscExchangeRate,
    UsdFundraiseContribution,
)
from purchase.services.funding_pool_refund_service import FundingPoolRefundService
from purchase.services.funding_pool_service import FundingPoolService
from purchase.services.fundraise_service import FundraiseService
from reputation.models import BountyFee
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import (
    GRANT as GRANT_DOC,
)
from researchhub_document.related_models.constants.document_type import (
    PREREGISTRATION,
)
from user.tests.helpers import create_random_authenticated_user, create_user


class FundingPoolRefundSetupMixin:
    def _set_up_pool(self):
        self.creator = create_random_authenticated_user("refund_pool_creator")
        post = create_post(created_by=self.creator, document_type=GRANT_DOC)
        self.grant = Grant.objects.create(
            created_by=self.creator,
            unified_document=post.unified_document,
            amount=Decimal("10000.00"),
            currency="USD",
            organization="Test Org",
            description="Test grant",
            status=Grant.OPEN,
        )
        self.pool_service = FundingPoolService()
        self.pool = self.pool_service.create_pool_for_grant(self.grant)
        self.refund_service = FundingPoolRefundService()

        # 9% fee: 7% revenue + 2% DAO
        BountyFee.objects.create(rh_pct=0.07, dao_pct=0.02)
        RscExchangeRate.objects.create(rate=0.5, real_rate=0.5, target_currency="USD")
        create_user(email="bank@researchhub.com")
        create_user(email="revenue@researchhub.com")
        create_user(email="community@researchhub.com")

    def _give_rsc(self, user, amount, funding_credits=False):
        Balance.objects.create(
            amount=amount,
            user=user,
            content_type=ContentType.objects.get(model="distribution"),
            is_locked=funding_credits,
            lock_type=Balance.LockType.FUNDING_CREDIT if funding_credits else None,
        )

    def _contribute(self, name, amount, funding_credits=False):
        user = create_random_authenticated_user(name)
        self._give_rsc(user, Decimal(1000), funding_credits=funding_credits)
        self.pool_service.create_rsc_contribution(
            user, self.pool, Decimal(amount), use_credits=funding_credits
        )
        return user

    def _close_grant(self):
        self.grant.status = Grant.CLOSED
        self.grant.save(update_fields=["status"])

    def _proposal(self):
        applicant = create_random_authenticated_user("refund_applicant")
        proposal = create_post(created_by=applicant, document_type=PREREGISTRATION)
        application = GrantApplication.objects.create(
            grant=self.grant, preregistration_post=proposal, applicant=applicant
        )
        fundraise = FundraiseService().create_fundraise_with_escrow(
            user=applicant,
            unified_document=proposal.unified_document,
            goal_amount=Decimal("1000.00"),
            goal_currency="USD",
        )
        return application, fundraise


class FundingPoolRefundServiceTests(FundingPoolRefundSetupMixin, TestCase):
    def setUp(self):
        self._set_up_pool()

    def test_refund_unspent_pool_returns_gifts_and_fees(self):
        # Arrange
        alice = self._contribute("alice", 600)
        bob = self._contribute("bob", 400, funding_credits=True)
        self._close_grant()

        # Act
        self.refund_service.refund(self.pool, refunded_by=self.creator)

        # Assert: everyone is back where they started, credits stay credits
        self.assertEqual(alice.get_available_balance(), Decimal(1000))
        self.assertEqual(bob.get_funding_credits_balance(), Decimal(1000))
        self.assertEqual(bob.get_available_balance(), Decimal(0))

        self.pool.refresh_from_db()
        self.assertEqual(self.pool.status, FundingPool.CLOSED)
        self.assertEqual(self.pool.amount_holding, Decimal(0))
        self.assertEqual(self.pool.amount_refunded, Decimal(1000))

    def test_refund_partly_spent_pool_splits_what_is_left_by_share(self):
        # Arrange: 1,000 given, 500 allocated, 500 left
        alice = self._contribute("alice", 600)
        bob = self._contribute("bob", 400)
        application, _ = self._proposal()
        self.pool_service.distribute(
            self.pool, self.creator, Decimal(500), application.id
        )
        self._close_grant()

        # Act
        self.refund_service.refund(self.pool, refunded_by=self.creator)

        # Assert: each gets back half of their gift and half of their fee
        # alice paid 654 (600 + 54 fee) and gets 327 back
        self.assertEqual(alice.get_available_balance(), Decimal(673))
        # bob paid 436 (400 + 36 fee) and gets 218 back
        self.assertEqual(bob.get_available_balance(), Decimal(782))

        self.pool.refresh_from_db()
        self.assertEqual(self.pool.amount_holding, Decimal(0))
        self.assertEqual(self.pool.amount_distributed, Decimal(500))
        self.assertEqual(self.pool.amount_refunded, Decimal(500))

    def test_refund_requires_closed_rfp(self):
        # Arrange
        alice = self._contribute("alice", 600)

        # Act / Assert
        with self.assertRaises(ValueError):
            self.refund_service.refund(self.pool, refunded_by=self.creator)

        self.pool.refresh_from_db()
        self.assertEqual(self.pool.status, FundingPool.OPEN)
        self.assertEqual(self.pool.amount_holding, Decimal(600))
        self.assertEqual(alice.get_available_balance(), Decimal(346))

    def test_refund_rejects_expired_rfp_that_is_still_open(self):
        # Arrange
        self._contribute("alice", 600)
        self.grant.end_date = timezone.now() - timedelta(days=1)
        self.grant.save(update_fields=["end_date"])

        # Act / Assert
        with self.assertRaises(ValueError):
            self.refund_service.refund(self.pool, refunded_by=self.creator)

        self.pool.refresh_from_db()
        self.assertEqual(self.pool.amount_holding, Decimal(600))

    def test_second_refund_pays_nothing(self):
        # Arrange
        alice = self._contribute("alice", 600)
        self._close_grant()
        self.refund_service.refund(self.pool, refunded_by=self.creator)
        balance_rows = Balance.objects.count()

        # Act / Assert
        with self.assertRaises(ValueError):
            self.refund_service.refund(self.pool, refunded_by=self.creator)

        self.assertEqual(Balance.objects.count(), balance_rows)
        self.assertEqual(alice.get_available_balance(), Decimal(1000))

    def test_refunded_pool_blocks_gifts_and_allocations(self):
        # Arrange
        self._contribute("alice", 600)
        application, _ = self._proposal()
        self.pool_service.distribute(
            self.pool, self.creator, Decimal(100), application.id
        )
        self._close_grant()
        self.refund_service.refund(self.pool, refunded_by=self.creator)
        self.pool.refresh_from_db()

        # Act / Assert
        self.assertFalse(self.pool.is_valid_for_contribution)
        self.assertFalse(self.pool.is_valid_for_distribution)
        with self.assertRaises(ValueError):
            self.pool_service.distribute(
                self.pool, self.creator, Decimal(1), application.id
            )

    def test_money_returned_after_refund_can_be_refunded_again(self):
        # Arrange: 300 allocated, the rest refunded, then the proposal closes
        alice = self._contribute("alice", 600)
        application, fundraise = self._proposal()
        self.pool_service.distribute(
            self.pool, self.creator, Decimal(300), application.id
        )
        self._close_grant()
        self.refund_service.refund(self.pool, refunded_by=self.creator)
        FundraiseService().close_fundraise(fundraise)
        self.pool.refresh_from_db()
        self.assertEqual(self.pool.amount_holding, Decimal(300))

        # Act
        self.refund_service.refund(self.pool, refunded_by=self.creator)

        # Assert: the whole gift and fee are back
        self.assertEqual(alice.get_available_balance(), Decimal(1000))
        self.pool.refresh_from_db()
        self.assertEqual(self.pool.amount_holding, Decimal(0))
        self.assertEqual(self.pool.amount_refunded, Decimal(600))

    def test_failed_credit_rolls_everything_back(self):
        # Arrange
        alice = self._contribute("alice", 600)
        bob = self._contribute("bob", 400)
        self._close_grant()
        real_credit = FundingPoolRefundService._credit_contributor
        calls = []

        def fail_second(service, pool, line):
            calls.append(line)
            if len(calls) == 2:
                return False
            return real_credit(service, pool, line)

        # Act
        with (
            patch.object(FundingPoolRefundService, "_credit_contributor", fail_second),
            self.assertRaises(RuntimeError),
        ):
            self.refund_service.refund(self.pool, refunded_by=self.creator)

        # Assert
        self.assertEqual(alice.get_available_balance(), Decimal(346))
        self.assertEqual(bob.get_available_balance(), Decimal(564))
        self.pool.refresh_from_db()
        self.assertEqual(self.pool.status, FundingPool.OPEN)
        self.assertEqual(self.pool.amount_holding, Decimal(1000))
        self.assertEqual(self.pool.amount_refunded, Decimal(0))

    def test_refund_records_unallocated_daf_dollars(self):
        # Arrange: one gift partly allocated, one untouched
        donor = create_random_authenticated_user("daf_donor")
        partly = UsdFundraiseContribution.objects.create(
            user=donor,
            funding_pool=self.pool,
            amount_cents=10000,
            fee_cents=900,
            origin_fund_id="fund-1",
            destination_org_id="",
        )
        untouched = UsdFundraiseContribution.objects.create(
            user=donor,
            funding_pool=self.pool,
            amount_cents=5000,
            fee_cents=450,
            origin_fund_id="fund-1",
            destination_org_id="",
        )
        _, fundraise = self._proposal()
        UsdFundraiseContribution.objects.create(
            user=donor,
            fundraise=fundraise,
            amount_cents=4000,
            origin_fund_id="fund-1",
            destination_org_id="org-1",
            source_contribution=partly,
        )
        self._close_grant()

        # Act
        self.refund_service.refund(self.pool, refunded_by=self.creator)

        # Assert
        partly.refresh_from_db()
        untouched.refresh_from_db()
        self.assertEqual(partly.refunded_cents, 6000)
        self.assertFalse(partly.is_refunded)
        self.assertEqual(untouched.refunded_cents, 5000)
        self.assertTrue(untouched.is_refunded)
        self.assertEqual(untouched.status, UsdFundraiseContribution.Status.CANCELLED)

        pool = FundingPool.objects.get(id=self.pool.id)
        self.assertEqual(pool.daf_holding_cents(), 0)
        self.assertEqual(pool.daf_distributed_cents(), 4000)

        rows = self.refund_service.export_daf_refunds(pool)
        self.assertEqual(
            [(row[2], row[7], row[8]) for row in rows],
            [(partly.id, "60.00", "5.40"), (untouched.id, "50.00", "4.50")],
        )

    def test_preview_matches_refund_and_changes_nothing(self):
        # Arrange
        alice = self._contribute("alice", 600)
        self._close_grant()

        # Act
        preview = self.refund_service.preview(self.pool)

        # Assert
        self.assertEqual(preview["rsc_amount"], Decimal(600))
        self.assertEqual(preview["rsc_fee"], Decimal(54))
        self.assertEqual(len(preview["contributors"]), 1)
        self.assertEqual(preview["contributors"][0]["user_id"], alice.id)
        self.assertEqual(alice.get_available_balance(), Decimal(346))
        self.pool.refresh_from_db()
        self.assertEqual(self.pool.status, FundingPool.OPEN)


class FundingPoolRefundViewTests(FundingPoolRefundSetupMixin, APITestCase):
    def setUp(self):
        self._set_up_pool()
        self.alice = self._contribute("alice", 600)
        self._close_grant()
        self.moderator = create_random_authenticated_user(
            "refund_moderator", moderator=True
        )

    def test_regular_users_cannot_refund(self):
        # Arrange: the RFP creator and a contributor are not moderators
        for user in (self.creator, self.alice):
            self.client.force_authenticate(user)

            # Act
            responses = [
                self.client.post(f"/api/funding_pool/{self.pool.id}/refund/"),
                self.client.get(f"/api/funding_pool/{self.pool.id}/refund_preview/"),
                self.client.get(f"/api/funding_pool/{self.pool.id}/daf_refunds.csv/"),
            ]

            # Assert
            self.assertEqual([r.status_code for r in responses], [403, 403, 403])

        self.pool.refresh_from_db()
        self.assertEqual(self.pool.amount_holding, Decimal(600))

    def test_moderator_refund_ignores_request_body(self):
        # Arrange
        self.client.force_authenticate(self.moderator)

        # Act
        response = self.client.post(
            f"/api/funding_pool/{self.pool.id}/refund/",
            {"amount": "999999", "user_id": self.moderator.id},
            format="json",
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], FundingPool.CLOSED)
        self.assertEqual(self.alice.get_available_balance(), Decimal(1000))
        self.assertEqual(self.moderator.get_available_balance(), Decimal(0))

    def test_moderator_preview(self):
        # Arrange
        self.client.force_authenticate(self.moderator)

        # Act
        response = self.client.get(f"/api/funding_pool/{self.pool.id}/refund_preview/")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Decimal(response.data["rsc_amount"]), Decimal(600))

    def test_refund_open_rfp_is_rejected(self):
        # Arrange
        self.grant.status = Grant.OPEN
        self.grant.save(update_fields=["status"])
        self.client.force_authenticate(self.moderator)

        # Act
        response = self.client.post(f"/api/funding_pool/{self.pool.id}/refund/")

        # Assert
        self.assertEqual(response.status_code, 400)
