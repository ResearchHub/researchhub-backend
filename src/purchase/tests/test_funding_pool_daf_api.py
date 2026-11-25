from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APITestCase

from analytics.services.insights.funding import get_funding_metrics
from analytics.services.insights.period import ReportPeriod
from organizations.models import NonprofitFundraiseLink, NonprofitOrg
from purchase.endaoment import EndaomentService
from purchase.models import (
    FundingPool,
    Grant,
    GrantApplication,
    RscExchangeRate,
    UsdFundraiseContribution,
)
from purchase.services.funding_overview_service import FundingOverviewService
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


@patch.object(
    EndaomentService,
    "transfer_to_researchhub_fund",
    return_value={"id": "transfer-api"},
)
class FundingPoolDafApiTests(APITestCase):
    def setUp(self):
        self.creator = create_random_authenticated_user("daf_api_creator")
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
        self.pool = FundingPoolService().create_pool_for_grant(self.grant)
        self.donor = create_random_authenticated_user("daf_api_donor")
        RscExchangeRate.objects.create(
            rate=0.5, real_rate=0.5, price_source="COIN_GECKO", target_currency="USD"
        )
        BountyFee.objects.create(rh_pct=0.07, dao_pct=0.02)
        create_user(email="bank@researchhub.com")
        create_user(email="revenue@researchhub.com")

    def _gift(self, amount_cents=10_000_000, user=None, **extra):
        self.client.force_authenticate(user or self.donor)
        return self.client.post(
            f"/api/funding_pool/{self.pool.id}/create_contribution/",
            {
                "amount": amount_cents,
                "amount_currency": "USD",
                "origin_fund_id": "fund-1",
                **extra,
            },
            format="json",
        )

    def _proposal(self, nonprofit=True):
        applicant = create_random_authenticated_user("daf_api_applicant")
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

    def _allocate(self, application, amount_cents, user=None):
        self.client.force_authenticate(user or self.creator)
        return self.client.post(
            f"/api/funding_pool/{self.pool.id}/distribute_daf/",
            {"amount_cents": amount_cents, "application_id": application.id},
            format="json",
        )

    def test_gift_returns_pool_with_daf_fields(self, transfer):
        # Act
        response = self._gift()

        # Assert
        self.assertEqual(response.status_code, 200)
        transfer.assert_called_once()
        self.assertEqual(transfer.call_args.kwargs["amount_cents"], 10_900_000)
        data = response.data
        self.assertTrue(data["accepts_daf"])
        self.assertEqual(data["daf_amount_raised"], {"usd": 100000.0})
        self.assertEqual(data["daf_amount_holding"], {"usd": 100000.0})
        self.assertEqual(data["daf_amount_distributed"], {"usd": 0.0})
        self.assertEqual(data["amount_raised"]["usd"], 100000.0)
        self.assertAlmostEqual(float(data["amount_raised"]["rsc"]), 200000.0)
        self.assertEqual(float(data["amount_holding"]["rsc"]), 0.0)
        self.assertEqual(data["contributors"]["total"], 1)
        top = data["contributors"]["top"][0]
        self.assertEqual(top["id"], self.donor.id)
        self.assertEqual(top["total_contribution"]["usd"], 100000.0)

    def test_gift_without_exchange_rate_still_succeeds(self, transfer):
        """A DAF-only pool must serialize when no RSC rate exists, so a gift
        whose transfer already went out never comes back as a 500."""
        # Arrange
        RscExchangeRate.objects.all().delete()
        cache.delete(RscExchangeRate._LATEST_EXCHANGE_RATE_CACHE_KEY)

        # Act
        response = self._gift()

        # Assert
        self.assertEqual(response.status_code, 200)
        transfer.assert_called_once()
        data = response.data
        self.assertEqual(data["daf_amount_raised"], {"usd": 100000.0})
        self.assertEqual(float(data["amount_raised"]["rsc"]), 0.0)
        self.assertIsNone(data["amount_raised"]["usd"])
        top = data["contributors"]["top"][0]
        self.assertEqual(top["id"], self.donor.id)
        self.assertEqual(float(top["total_contribution"]["rsc"]), 0.0)
        self.assertIsNone(top["total_contribution"]["usd"])

    def test_gift_error_messages(self, transfer):
        cases = [
            (
                {"origin_fund_id": ""},
                "origin_fund_id is required for USD contributions",
            ),
            (
                {"amount_currency": "RSC"},
                "origin_fund_id requires USD amount_currency",
            ),
            ({"amount": 99}, "Invalid amount. Minimum is $1.00"),
        ]
        for extra, message in cases:
            with self.subTest(message=message):
                # Act
                response = self._gift(**extra)

                # Assert
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data["message"], message)

        self.grant.accepts_daf = False
        self.grant.save()
        response = self._gift()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data["message"],
            "This funding pool does not accept donor-advised fund gifts",
        )
        transfer.assert_not_called()

    def test_distribute_daf(self, transfer):
        # Arrange
        self._gift(5000)
        application, fundraise = self._proposal()

        # Act
        response = self._allocate(application, 2000)

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["daf_amount_holding"], {"usd": 30.0})
        self.assertEqual(response.data["daf_amount_distributed"], {"usd": 20.0})
        self.assertEqual(response.data["amount_raised"]["usd"], 50.0)
        self.assertEqual(fundraise.usd_contributions.count(), 1)

    def test_distribute_daf_errors(self, transfer):
        # Arrange
        self._gift(5000)
        application, _ = self._proposal()
        plain_application, _ = self._proposal(nonprofit=False)
        stranger = create_random_authenticated_user("daf_api_stranger")

        # Act
        forbidden = self._allocate(application, 1000, user=stranger)
        not_nonprofit = self._allocate(plain_application, 1000)
        too_much = self._allocate(application, 6000)
        too_small = self._allocate(application, 99)

        # Assert
        self.assertEqual(forbidden.status_code, 403)
        self.assertEqual(not_nonprofit.status_code, 400)
        self.assertEqual(
            not_nonprofit.data["message"], "Proposal is not linked to a nonprofit"
        )
        self.assertEqual(too_much.status_code, 400)
        self.assertEqual(
            too_much.data["message"], "Insufficient donor-advised fund balance"
        )
        self.assertEqual(too_small.status_code, 400)

    def test_list_endpoint_includes_daf_fields(self, transfer):
        # Arrange
        self._gift(5000)
        self.client.force_authenticate(self.creator)

        # Act
        response = self.client.get("/api/funding_pool/")

        # Assert
        self.assertEqual(response.status_code, 200)
        row = next(r for r in response.data["results"] if r["id"] == self.pool.id)
        self.assertEqual(row["daf_amount_raised"], {"usd": 50.0})
        self.assertTrue(row["accepts_daf"])

    def test_count_once(self, transfer):
        """One $100k gift + five $20k allocations: each place counts it once."""
        # Arrange
        period_start = timezone.now() - timedelta(minutes=1)
        proposals = [self._proposal() for _ in range(5)]
        with patch("feed.signals.purchase_signals.create_feed_entry") as feed_task:
            with self.captureOnCommitCallbacks(execute=True):
                self._gift(10_000_000)
            for application, _fundraise in proposals:
                with self.captureOnCommitCallbacks(execute=True):
                    response = self._allocate(application, 2_000_000)
                self.assertEqual(response.status_code, 200)
        gift = UsdFundraiseContribution.objects.get(funding_pool=self.pool)
        usd_ct = ContentType.objects.get_for_model(UsdFundraiseContribution)
        period = ReportPeriod(
            start=period_start,
            end=timezone.now() + timedelta(minutes=1),
            label="test",
        )

        # Act
        metrics = get_funding_metrics(period)
        overview = FundingOverviewService().get_funding_overview(self.donor)
        csv_rows = [
            FundraiseService().export_usd_contributions(fundraise)
            for _application, fundraise in proposals
        ]
        self.client.force_authenticate(self.donor)
        donor_list = self.client.get("/api/fundraise/usd_contributions/")

        # Assert
        self.assertEqual(metrics["funded"]["usd"], 0)
        self.assertEqual(metrics["funded"]["payment_methods"]["daf"], 0)
        self.assertEqual(overview["distributed_funds"]["usd"], 100000.0)
        self.assertEqual(overview["supported_proposals"], [])
        self.assertEqual(len(overview["supported_grants"]), 1)
        self.assertEqual(
            overview["supported_grants"][0]["funded_amount"]["usd"], 100000.0
        )
        for (_application, fundraise), rows in zip(proposals, csv_rows):
            self.assertEqual(fundraise.get_amount_raised("USD"), 20000.0)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][-2], gift.id)
        pool = FundingPool.objects.get(id=self.pool.id)
        self.assertEqual(pool.daf_raised_cents(), 10_000_000)
        self.assertEqual(pool.daf_holding_cents(), 0)
        results = donor_list.data.get("results", donor_list.data)
        self.assertEqual([row["id"] for row in results], [gift.id])
        self.assertEqual(results[0]["funding_pool"], self.pool.id)
        self.assertIsNone(results[0]["fundraise"])
        usd_entries = [
            c.kwargs["args"]
            for c in feed_task.apply_async.call_args_list
            if c.kwargs["args"][1] == usd_ct.id
        ]
        allocation_ids = set(
            UsdFundraiseContribution.objects.allocations().values_list("id", flat=True)
        )
        self.assertEqual(len(usd_entries), 6)
        self.assertIn((gift.id, self.donor.id), [(e[0], e[4]) for e in usd_entries])
        self.assertEqual(
            {e[0] for e in usd_entries if e[4] == self.creator.id}, allocation_ids
        )
