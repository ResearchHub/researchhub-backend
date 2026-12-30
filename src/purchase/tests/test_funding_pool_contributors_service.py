from decimal import Decimal

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from purchase.models import FundingPool, Grant, Purchase
from purchase.related_models.constants.currency import USD
from purchase.related_models.constants.rsc_exchange_currency import COIN_GECKO
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from purchase.related_models.usd_fundraise_contribution_model import (
    UsdFundraiseContribution,
)
from purchase.services.funding_pool_contributors_service import (
    FundingPoolContributorsService,
)
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import GRANT
from user.tests.helpers import create_random_authenticated_user


class FundingPoolContributorsServiceTests(TestCase):
    """FundingPoolContributorsService ranks paid pool contributions by user."""

    def setUp(self):
        self.service = FundingPoolContributorsService()
        self.creator = create_random_authenticated_user("pool_model_creator")
        self.pool_ct = ContentType.objects.get_for_model(FundingPool)
        self.pool = self._create_pool()

    def _create_pool(self):
        post = create_post(created_by=self.creator, document_type=GRANT)
        grant = Grant.objects.create(
            created_by=self.creator,
            unified_document=post.unified_document,
            amount=1000,
            currency="USD",
            organization="Org",
            description="desc",
        )
        return FundingPool.objects.create(grant=grant, created_by=self.creator)

    def _contribute(self, user, amount, pool=None):
        return Purchase.objects.create(
            user=user,
            content_type=self.pool_ct,
            object_id=(pool or self.pool).id,
            purchase_method=Purchase.OFF_CHAIN,
            purchase_type=Purchase.FUNDING_POOL_CONTRIBUTION,
            paid_status=Purchase.PAID,
            amount=str(amount),
        )

    def _give_daf(self, user, amount_cents, pool=None):
        return UsdFundraiseContribution.objects.create(
            user=user,
            funding_pool=pool or self.pool,
            amount_cents=amount_cents,
            origin_fund_id="fund",
            destination_org_id="org",
        )

    def _set_rate(self, usd_per_rsc):
        RscExchangeRate.objects.create(
            price_source=COIN_GECKO,
            rate=usd_per_rsc,
            real_rate=usd_per_rsc,
            target_currency=USD,
        )

    def test_sums_per_user_and_ranks_by_total(self):
        # Arrange
        small = create_random_authenticated_user("pool_small")
        big = create_random_authenticated_user("pool_big")
        self._contribute(small, 100)
        self._contribute(big, 60)
        self._contribute(big, 70)

        # Act
        summary = self.service.get_summary(self.pool.id)

        # Assert
        self.assertEqual(summary["total"], 2)
        self.assertEqual([c["user"] for c in summary["top"]], [big, small])
        self.assertEqual(summary["top"][0]["total_rsc"], Decimal(130))
        self.assertEqual(summary["top"][1]["total_rsc"], Decimal(100))

    def test_summaries_rank_each_pool_and_keep_its_top(self):
        # Arrange
        other_pool = self._create_pool()
        empty_pool = self._create_pool()
        funders = [create_random_authenticated_user(f"pool_rank_{i}") for i in range(4)]
        for funder, amount in zip(funders, (10, 40, 30, 20)):
            self._contribute(funder, amount)
        self._contribute(funders[0], 5, pool=other_pool)

        # Act
        summaries = self.service.get_summaries(
            [self.pool.id, other_pool.id, empty_pool.id], limit=3
        )

        # Assert
        self.assertEqual(summaries[self.pool.id]["total"], 4)
        self.assertEqual(
            [c["user"] for c in summaries[self.pool.id]["top"]],
            [funders[1], funders[2], funders[3]],
        )
        self.assertEqual(summaries[other_pool.id]["total"], 1)
        self.assertEqual(summaries[other_pool.id]["top"][0]["total_rsc"], Decimal(5))
        self.assertEqual(summaries[empty_pool.id], {"total": 0, "top": []})

    def test_summaries_rank_dollar_gifts_by_their_usd_value(self):
        # Arrange: 100 RSC at $0.50 is $50, less than a $60 DAF gift.
        self._set_rate(0.5)
        rsc_funder = create_random_authenticated_user("pool_rsc_funder")
        daf_funder = create_random_authenticated_user("pool_daf_funder")
        self._contribute(rsc_funder, 100)
        self._give_daf(daf_funder, amount_cents=6000)

        # Act
        summary = self.service.get_summary(self.pool.id)

        # Assert
        self.assertEqual(summary["total"], 2)
        self.assertEqual([c["user"] for c in summary["top"]], [daf_funder, rsc_funder])
        self.assertEqual(summary["top"][0]["total_daf_usd_cents"], 6000)
        self.assertEqual(summary["top"][0]["total_rsc"], Decimal(0))

    def test_summaries_leave_out_people_who_deleted_their_account(self):
        # Arrange: the two largest funders, one of them also a DAF donor,
        # deleted their account.
        self._set_rate(0.5)
        funders = [
            create_random_authenticated_user(f"pool_deleted_{i}") for i in range(4)
        ]
        for funder, amount in zip(funders, (40, 30, 20, 10)):
            self._contribute(funder, amount)
        self._give_daf(funders[1], amount_cents=5000)
        funders[0].delete()
        funders[1].delete()

        # Act
        summary = self.service.get_summaries([self.pool.id], limit=3)[self.pool.id]

        # Assert
        self.assertEqual(summary["total"], 2)
        self.assertEqual([c["user"] for c in summary["top"]], [funders[2], funders[3]])

    def test_summaries_take_the_same_queries_for_any_number_of_pools(self):
        # Arrange
        self._set_rate(0.5)
        pools = [self.pool, *(self._create_pool() for _ in range(3))]
        for i, pool in enumerate(pools):
            for j in range(3):
                funder = create_random_authenticated_user(f"pool_queries_{i}_{j}")
                self._contribute(funder, 10 + j, pool=pool)
            daf_funder = create_random_authenticated_user(f"pool_queries_daf_{i}")
            self._give_daf(daf_funder, amount_cents=500, pool=pool)

        def count_queries(pool_ids):
            with CaptureQueriesContext(connection) as ctx:
                self.service.get_summaries(pool_ids, limit=3)
            return len(ctx.captured_queries)

        count_queries([self.pool.id])  # warm the rate and content type caches

        # Act
        one_pool = count_queries([self.pool.id])
        four_pools = count_queries([pool.id for pool in pools])

        # Assert
        self.assertEqual(four_pools, one_pool)
        self.assertEqual(one_pool, 3)  # RSC gifts, DAF gifts, then the users
