from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory, APITestCase

from feed.views.grant_feed_view import GrantFeedViewSet
from purchase.models import Fundraise, Grant, GrantApplication, Purchase
from purchase.related_models.constants.currency import USD
from purchase.related_models.constants.rsc_exchange_currency import COIN_GECKO
from purchase.related_models.funding_pool_model import FundingPool
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from purchase.related_models.usd_fundraise_contribution_model import (
    UsdFundraiseContribution,
)
from researchhub_document.helpers import create_post
from researchhub_document.models import DocumentFilter
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
)
from researchhub_document.related_models.researchhub_post_model import ResearchhubPost
from researchhub_document.related_models.researchhub_unified_document_model import (
    ResearchhubUnifiedDocument,
)
from user.tests.helpers import create_random_authenticated_user


def _public_cache_key(params=None):
    request = Request(APIRequestFactory().get("/api/grant_feed/", params))
    return GrantFeedViewSet().get_cache_key(request, "grants") + ":public"


class GrantFeedViewTests(APITestCase):
    def setUp(self):
        # Clear any existing data to avoid test interference
        cache.clear()  # Clear cache to avoid test interference
        GrantApplication.objects.all().delete()
        Grant.objects.all().delete()
        ResearchhubPost.objects.filter(document_type=GRANT).delete()
        # Create users
        self.moderator = create_random_authenticated_user(
            "grant_feed_moderator", moderator=True
        )
        self.user = create_random_authenticated_user("grant_feed_user")

        # Create grant posts
        self.open_post = create_post(
            created_by=self.moderator, document_type=GRANT, title="Open Grant"
        )
        self.closed_post = create_post(
            created_by=self.moderator, document_type=GRANT, title="Closed Grant"
        )
        self.completed_post = create_post(
            created_by=self.moderator, document_type=GRANT, title="Completed Grant"
        )

        # Create grants with different statuses
        self.open_grant = Grant.objects.create(
            created_by=self.moderator,
            unified_document=self.open_post.unified_document,
            amount=Decimal("50000.00"),
            currency="USD",
            organization="NSF",
            description="Open research grant",
            status=Grant.OPEN,
            end_date=datetime.now(UTC) + timedelta(days=30),
        )

        self.closed_grant = Grant.objects.create(
            created_by=self.moderator,
            unified_document=self.closed_post.unified_document,
            amount=Decimal("75000.00"),
            currency="USD",
            organization="NIH",
            description="Closed research grant",
            status=Grant.CLOSED,
            end_date=datetime.now(UTC) - timedelta(days=10),
        )

        self.completed_grant = Grant.objects.create(
            created_by=self.moderator,
            unified_document=self.completed_post.unified_document,
            amount=Decimal("100000.00"),
            currency="USD",
            organization="DOE",
            description="Completed research grant",
            status=Grant.COMPLETED,
            end_date=datetime.now(UTC) - timedelta(days=5),
        )

    def tearDown(self):
        """Clean up after each test"""
        GrantApplication.objects.all().delete()
        Grant.objects.all().delete()
        ResearchhubPost.objects.filter(document_type=GRANT).delete()
        cache.clear()  # Clear cache to avoid test interference

    def test_delete_is_not_allowed_for_anonymous_users(self):
        """Verify the public grant feed cannot delete its backing posts."""
        # Arrange
        self.client.force_authenticate(user=None)

        # Act
        response = self.client.delete(f"/api/grant_feed/{self.open_post.id}/")

        # Assert
        self.assertEqual(response.status_code, 405)
        self.assertTrue(ResearchhubPost.objects.filter(id=self.open_post.id).exists())

    def test_grant_feed_list_authenticated(self):
        """Test that authenticated users can access the grant feed"""
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/grant_feed/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["results"]), 3)

    def test_grant_feed_list_unauthenticated(self):
        """Test that unauthenticated users can access the grant feed (public access)"""
        response = self.client.get("/api/grant_feed/")
        self.assertEqual(response.status_code, 200)

    def test_last_page_has_no_next_link(self):
        # Arrange
        self.client.force_authenticate(self.user)

        # Act
        first = self.client.get("/api/grant_feed/", {"page_size": 2})
        last = self.client.get("/api/grant_feed/", {"page": 2, "page_size": 2})

        # Assert
        self.assertEqual(len(first.data["results"]), 2)
        self.assertIsNotNone(first.data["next"])
        self.assertEqual(len(last.data["results"]), 1)
        self.assertIsNone(last.data["next"])

    def test_grant_feed_returns_all_grants(self):
        """
        Test that grant feed returns all grants (no filtering by status/organization)
        """
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/grant_feed/")

        self.assertEqual(response.status_code, 200)
        # Should return all 3 grants since we removed filtering
        self.assertEqual(len(response.data["results"]), 3)

    def test_grant_feed_order_open_first(self):
        """Test that grant feed orders OPEN grants first"""
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/grant_feed/")

        self.assertEqual(response.status_code, 200)
        results = response.data["results"]

        # First result should be the OPEN grant
        first_result = results[0]
        self.assertEqual(first_result["content_object"]["title"], "Open Grant")

    def _create_grant_post(
        self, title, amount, status=Grant.OPEN, end_date=None, created_days_ago=0
    ):
        post = create_post(created_by=self.moderator, document_type=GRANT, title=title)
        ResearchhubPost.objects.filter(id=post.id).update(
            created_date=datetime.now(UTC) - timedelta(days=created_days_ago)
        )
        if end_date is None and status == Grant.OPEN:
            end_date = datetime.now(UTC) + timedelta(days=30)
        grant = Grant.objects.create(
            created_by=self.moderator,
            unified_document=post.unified_document,
            amount=Decimal(amount),
            currency="USD",
            organization="Org",
            description=title,
            status=status,
            end_date=end_date,
        )
        return post, grant

    def _create_pool(self, grant, holding="0", distributed="0"):
        return FundingPool.objects.create(
            grant=grant,
            created_by=self.moderator,
            amount_holding=Decimal(holding),
            amount_distributed=Decimal(distributed),
        )

    def _give_daf_to_pool(self, pool, amount_cents, is_refunded=False):
        return UsdFundraiseContribution.objects.create(
            user=self.user,
            funding_pool=pool,
            amount_cents=amount_cents,
            origin_fund_id="fund",
            destination_org_id="org",
            is_refunded=is_refunded,
        )

    def _amount_raised_titles(self):
        response = self.client.get(
            "/api/grant_feed/", {"ordering": "amount_raised", "page_size": 100}
        )
        self.assertEqual(response.status_code, 200)
        return [r["content_object"]["title"] for r in response.data["results"]]

    def test_amount_raised_ranks_open_grant_before_larger_closed_grant(self):
        # Arrange
        self._create_grant_post("Big Closed", "500000.00", status=Grant.CLOSED)
        self._create_grant_post("Small Open", "10000.00")
        self.client.force_authenticate(self.user)

        # Act
        titles = self._amount_raised_titles()

        # Assert
        self.assertLess(titles.index("Small Open"), titles.index("Big Closed"))

    def test_amount_raised_ranks_expired_open_between_open_and_closed(self):
        # Arrange
        self._create_grant_post(
            "Expired Open",
            "900000.00",
            end_date=datetime.now(UTC) - timedelta(days=1),
        )
        self._create_grant_post("Big Closed", "500000.00", status=Grant.CLOSED)
        self._create_grant_post("Small Open", "10000.00")
        self.client.force_authenticate(self.user)

        # Act
        titles = self._amount_raised_titles()

        # Assert
        self.assertEqual(
            titles,
            [
                "Open Grant",  # $50K
                "Small Open",  # $10K
                "Expired Open",
                "Big Closed",  # $500K
                "Completed Grant",  # $100K
                "Closed Grant",  # $75K
            ],
        )

    def test_amount_raised_counts_pool_rsc_at_feed_rate(self):
        # Arrange
        RscExchangeRate.objects.create(
            price_source=COIN_GECKO, rate=0.5, real_rate=0.5, target_currency=USD
        )
        _, pooled_grant = self._create_grant_post(
            "Pooled", "100000.00", created_days_ago=2
        )
        self._create_pool(pooled_grant, holding="600", distributed="400")
        self._create_grant_post("No Pool", "100000.00", created_days_ago=1)
        self.client.force_authenticate(self.user)

        # Act
        titles = self._amount_raised_titles()

        # Assert
        self.assertLess(titles.index("Pooled"), titles.index("No Pool"))

    def test_amount_raised_counts_pool_daf_cents(self):
        # Arrange
        _, pooled_grant = self._create_grant_post(
            "DAF Pooled", "100000.00", created_days_ago=2
        )
        pool = self._create_pool(pooled_grant)
        self._give_daf_to_pool(pool, amount_cents=5000)
        self._create_grant_post("No Pool", "100000.00", created_days_ago=1)
        self.client.force_authenticate(self.user)

        # Act
        titles = self._amount_raised_titles()

        # Assert
        self.assertLess(titles.index("DAF Pooled"), titles.index("No Pool"))

    def test_amount_raised_ignores_refunded_daf_gifts(self):
        # Arrange
        _, pooled_grant = self._create_grant_post(
            "Refunded DAF", "100000.00", created_days_ago=2
        )
        pool = self._create_pool(pooled_grant)
        self._give_daf_to_pool(pool, amount_cents=5000, is_refunded=True)
        self._create_grant_post("No Pool", "100000.00", created_days_ago=1)
        self.client.force_authenticate(self.user)

        # Act
        titles = self._amount_raised_titles()

        # Assert
        self.assertLess(titles.index("No Pool"), titles.index("Refunded DAF"))

    def test_amount_raised_counts_each_daf_gift_once_per_grant(self):
        # Arrange
        RscExchangeRate.objects.create(
            price_source=COIN_GECKO, rate=1.0, real_rate=1.0, target_currency=USD
        )
        # $100K + 100 RSC ($100) + 2 x $25 DAF = $100,150. A pool join that
        # multiplied rows would push it past the $100,175 grant.
        _, pooled_grant = self._create_grant_post(
            "Pooled", "100000.00", created_days_ago=2
        )
        pool = self._create_pool(pooled_grant, holding="100")
        self._give_daf_to_pool(pool, amount_cents=2500)
        self._give_daf_to_pool(pool, amount_cents=2500)
        self._create_grant_post("Slightly Bigger", "100175.00", created_days_ago=3)
        self._create_grant_post("Slightly Smaller", "100125.00", created_days_ago=1)
        self.client.force_authenticate(self.user)

        # Act
        titles = self._amount_raised_titles()

        # Assert
        self.assertEqual(titles[:3], ["Slightly Bigger", "Pooled", "Slightly Smaller"])

    def test_amount_raised_sums_every_grant_on_a_post_once(self):
        # Arrange
        multi_post, _ = self._create_grant_post("Two Grants", "60000.00")
        Grant.objects.create(
            created_by=self.moderator,
            unified_document=multi_post.unified_document,
            amount=Decimal("60000.00"),
            currency="USD",
            organization="Org",
            description="Second grant",
            status=Grant.OPEN,
            end_date=datetime.now(UTC) + timedelta(days=30),
        )
        self._create_grant_post("One Grant", "110000.00")
        self.client.force_authenticate(self.user)

        # Act
        titles = self._amount_raised_titles()

        # Assert
        self.assertEqual(titles.count("Two Grants"), 1)
        self.assertLess(titles.index("Two Grants"), titles.index("One Grant"))

    def test_amount_raised_equal_totals_fall_back_to_newest(self):
        # Arrange
        self._create_grant_post("Older", "100000.00", created_days_ago=2)
        self._create_grant_post("Newer", "100000.00", created_days_ago=1)
        self.client.force_authenticate(self.user)

        # Act
        titles = self._amount_raised_titles()

        # Assert
        self.assertEqual(titles[:2], ["Newer", "Older"])

    def test_amount_raised_ignores_pool_rsc_without_exchange_rate(self):
        # Arrange
        _, pooled_grant = self._create_grant_post(
            "Pooled", "100000.00", created_days_ago=2
        )
        self._create_pool(pooled_grant, holding="1000000")
        self._create_grant_post("No Pool", "100000.00", created_days_ago=1)
        self.client.force_authenticate(self.user)

        # Act
        titles = self._amount_raised_titles()

        # Assert
        self.assertEqual(titles[:2], ["No Pool", "Pooled"])

    def _titles_for(self, ordering):
        response = self.client.get(
            "/api/grant_feed/", {"ordering": ordering, "page_size": 100}
        )
        self.assertEqual(response.status_code, 200)
        return [r["content_object"]["title"] for r in response.data["results"]]

    def test_upvotes_ranks_open_grants_before_more_upvoted_closed_ones(self):
        # Arrange
        expired_post, _ = self._create_grant_post(
            "Expired Open",
            "1000.00",
            end_date=datetime.now(UTC) - timedelta(days=1),
        )
        for post, upvotes in (
            (self.closed_post, 100),
            (expired_post, 50),
            (self.completed_post, 10),
        ):
            post.unified_document.document_filter = DocumentFilter.objects.create(
                upvoted_all=upvotes
            )
            post.unified_document.save(update_fields=["document_filter"])
        self.client.force_authenticate(self.user)

        # Act
        titles = self._titles_for("upvotes")

        # Assert
        self.assertEqual(
            titles,
            ["Open Grant", "Expired Open", "Closed Grant", "Completed Grant"],
        )

    def test_most_applicants_ranks_open_grants_before_busier_closed_ones(self):
        # Arrange
        applicant = create_random_authenticated_user("open_first_applicant")
        for i in range(2):
            proposal = create_post(
                created_by=applicant,
                document_type=PREREGISTRATION,
                title=f"Proposal {i}",
            )
            GrantApplication.objects.create(
                grant=self.closed_grant,
                preregistration_post=proposal,
                applicant=applicant,
            )
        self.client.force_authenticate(self.user)

        # Act
        titles = self._titles_for("most_applicants")

        # Assert
        self.assertEqual(titles[0], "Open Grant")
        self.assertLess(titles.index("Closed Grant"), titles.index("Completed Grant"))

    def test_amount_raised_adds_no_per_row_queries(self):
        # Arrange
        RscExchangeRate.objects.create(
            price_source=COIN_GECKO, rate=0.5, real_rate=0.5, target_currency=USD
        )
        self.client.force_authenticate(self.user)

        def count_queries(ordering):
            cache.clear()
            with CaptureQueriesContext(connection) as ctx:
                self.client.get(
                    "/api/grant_feed/", {"ordering": ordering, "page_size": 100}
                )
            return len(ctx.captured_queries)

        def amount_raised_overhead():
            # The list serializer's own per-row queries are the same for every
            # ordering, so compare against newest on the same rows.
            count_queries("newest")  # warm per-process caches (content types)
            return count_queries("amount_raised") - count_queries("newest")

        few_rows_overhead = amount_raised_overhead()
        for i in range(5):
            _, grant = self._create_grant_post(f"Pooled {i}", "1000.00")
            pool = self._create_pool(grant, holding="10")
            self._give_daf_to_pool(pool, amount_cents=100)

        # Act
        many_rows_overhead = amount_raised_overhead()

        # Assert
        self.assertEqual(many_rows_overhead, few_rows_overhead)
        self.assertLessEqual(many_rows_overhead, 1)  # at most the rate lookup

    def _give_rsc_to_pool(self, pool, user, amount):
        return Purchase.objects.create(
            user=user,
            content_type=ContentType.objects.get_for_model(FundingPool),
            object_id=pool.id,
            purchase_method=Purchase.OFF_CHAIN,
            purchase_type=Purchase.FUNDING_POOL_CONTRIBUTION,
            paid_status=Purchase.PAID,
            amount=str(amount),
        )

    def _pool_in(self, results, grant):
        pools = [
            entry_grant["funding_pool"]
            for result in results
            if (entry_grant := result["content_object"]["grant"])
            and entry_grant["id"] == grant.id
        ]
        self.assertEqual(len(pools), 1, f"grant {grant.id} is not in the feed once")
        return pools[0]

    def test_pools_ship_their_top_contributors(self):
        # Arrange
        RscExchangeRate.objects.create(
            price_source=COIN_GECKO, rate=0.5, real_rate=0.5, target_currency=USD
        )
        pool = self._create_pool(self.open_grant, holding="100")
        funders = [
            create_random_authenticated_user(f"grant_feed_funder_{i}") for i in range(4)
        ]
        for funder, amount in zip(funders, (10, 40, 30, 20)):
            self._give_rsc_to_pool(pool, funder, amount)
        self.client.force_authenticate(self.user)

        # Act
        response = self.client.get("/api/grant_feed/", {"status": "OPEN"})

        # Assert
        self.assertEqual(response.status_code, 200)
        contributors = self._pool_in(response.data["results"], self.open_grant)[
            "contributors"
        ]
        self.assertEqual(contributors["total"], 4)
        self.assertEqual(
            [c["id"] for c in contributors["top"]],
            [funders[1].id, funders[2].id, funders[3].id],
        )
        first = contributors["top"][0]
        self.assertEqual(
            set(first),
            {"id", "first_name", "last_name", "author_profile", "total_contribution"},
        )
        self.assertEqual(first["author_profile"]["id"], funders[1].author_profile.id)
        self.assertIn("profile_image", first["author_profile"])
        self.assertEqual(first["total_contribution"], {"rsc": Decimal(40), "usd": 20})

    def test_pool_without_contributors_ships_an_empty_list(self):
        # Arrange
        self._create_pool(self.open_grant)
        self.client.force_authenticate(self.user)

        # Act
        response = self.client.get("/api/grant_feed/", {"status": "OPEN"})

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self._pool_in(response.data["results"], self.open_grant)["contributors"],
            {"total": 0, "top": []},
        )

    def test_pool_contributors_add_one_query_per_page(self):
        # Arrange
        RscExchangeRate.objects.create(
            price_source=COIN_GECKO, rate=0.5, real_rate=0.5, target_currency=USD
        )
        self.client.force_authenticate(self.user)
        pools = [
            self._create_pool(
                self._create_grant_post(f"Pooled {i}", "1000.00")[1], holding="10"
            )
            for i in range(5)
        ]

        def count_queries():
            cache.clear()
            with CaptureQueriesContext(connection) as ctx:
                self.client.get("/api/grant_feed/", {"page_size": 100})
            return len(ctx.captured_queries)

        count_queries()  # warm per-process caches (content types)
        without_contributors = count_queries()
        for i, pool in enumerate(pools):
            for j in range(4):
                funder = create_random_authenticated_user(f"grant_feed_q_{i}_{j}")
                self._give_rsc_to_pool(pool, funder, 10 + j)
            self._give_daf_to_pool(pool, amount_cents=100)

        # Act
        with_contributors = count_queries()

        # Assert: the funders' users come in one query, however many pools
        # and funders the page holds.
        self.assertEqual(with_contributors, without_contributors + 1)

    def _apply_with_funded_proposals(self, grant, count):
        for i in range(count):
            applicant = create_random_authenticated_user(
                f"grant_feed_applicant_{grant.id}_{i}"
            )
            proposal = create_post(
                created_by=applicant,
                document_type=PREREGISTRATION,
                title=f"Proposal {grant.id}-{i}",
            )
            Fundraise.objects.create(
                created_by=applicant,
                unified_document=proposal.unified_document,
                status=Fundraise.COMPLETED,
                goal_amount=100,
            )
            GrantApplication.objects.create(
                grant=grant, preregistration_post=proposal, applicant=applicant
            )

    def test_list_queries_do_not_grow_with_grants_on_the_page(self):
        # Arrange
        RscExchangeRate.objects.create(
            price_source=COIN_GECKO, rate=0.5, real_rate=0.5, target_currency=USD
        )
        self._apply_with_funded_proposals(self.closed_grant, 2)

        def count_queries():
            cache.clear()
            with CaptureQueriesContext(connection) as ctx:
                response = self.client.get(
                    "/api/grant_feed/", {"status": "CLOSED", "page_size": 100}
                )
            self.assertEqual(response.status_code, 200)
            return len(response.data["results"]), len(ctx.captured_queries)

        count_queries()  # warm per-process caches (content types)
        few_cards, few_card_queries = count_queries()
        for i in range(4):
            _, grant = self._create_grant_post(f"Closed {i}", "1000.00", Grant.CLOSED)
            self._apply_with_funded_proposals(grant, 2)

        # Act
        many_cards, many_card_queries = count_queries()

        # Assert
        self.assertEqual(many_cards, few_cards + 4)
        self.assertEqual(many_card_queries, few_card_queries)

    def test_cache_warm_pages_ship_pool_contributors(self):
        # Arrange
        pool = self._create_pool(self.open_grant)
        funder = create_random_authenticated_user("grant_feed_warm_funder")
        self._give_rsc_to_pool(pool, funder, 10)

        # Act
        payload = GrantFeedViewSet.build_page_payload(1, segment=":public")

        # Assert
        contributors = self._pool_in(payload["results"], self.open_grant)[
            "contributors"
        ]
        self.assertEqual(contributors["total"], 1)
        self.assertEqual(contributors["top"][0]["id"], funder.id)

    def test_grant_feed_entry_serializer_fields(self):
        """Test that grant feed entries include the expected fields"""
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/grant_feed/?status=OPEN")

        self.assertEqual(response.status_code, 200)
        result = response.data["results"][0]

        # Check base feed entry fields
        self.assertIn("id", result)
        self.assertIn("content_type", result)
        self.assertIn("content_object", result)
        self.assertIn("action_date", result)
        self.assertIn("action", result)
        self.assertEqual(result["action"], "PUBLISH")
        self.assertNotIn("author", result)
        self.assertNotIn("metrics", result)
        self.assertNotIn("created_date", result)
        self.assertNotIn("hot_score_v2", result)

        # Check grant-specific fields are in the content_object.grant
        content_object = result["content_object"]
        self.assertIn("grant", content_object)
        grant_data = content_object["grant"]
        self.assertIn("organization", grant_data)
        self.assertIn("amount", grant_data)
        self.assertIn("is_expired", grant_data)
        self.assertIn("funding_pool", grant_data)
        self.assertEqual(grant_data["funding_mechanism"], Grant.FUNDING)

    def test_grant_feed_organization_field(self):
        """Test that the organization field is correctly populated"""
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/grant_feed/?status=OPEN")

        result = response.data["results"][0]
        grant_data = result["content_object"]["grant"]
        self.assertEqual(grant_data["organization"], "NSF")

    def test_grant_feed_grant_amount_field(self):
        """Test that the grant_amount field is correctly populated"""
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/grant_feed/?status=OPEN")

        result = response.data["results"][0]
        grant_amount = result["content_object"]["grant"]["amount"]

        self.assertEqual(grant_amount["usd"], 50000.0)
        self.assertNotIn("formatted", grant_amount)

    def test_grant_feed_is_expired_field(self):
        """Test that the is_expired field is correctly populated"""
        self.client.force_authenticate(self.user)

        # Get all grants and find the specific ones we want to test
        response = self.client.get("/api/grant_feed/")
        results = response.data["results"]

        # Find open grant (not expired)
        open_grant = None
        closed_grant = None

        for result in results:
            grant_data = result["content_object"]["grant"]
            if grant_data["status"] == "OPEN":
                open_grant = grant_data
            elif grant_data["status"] == "CLOSED":
                closed_grant = grant_data

        # Test open grant (not expired)
        self.assertIsNotNone(open_grant, "Open grant not found in results")
        self.assertFalse(open_grant["is_expired"])

        # Test closed grant (expired)
        self.assertIsNotNone(closed_grant, "Closed grant not found in results")
        self.assertTrue(closed_grant["is_expired"])

    def test_grant_feed_content_object_includes_grant_data(self):
        """Test that the content object includes grant-specific data"""
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/grant_feed/")

        # Should have results since we return all grants
        self.assertGreater(len(response.data["results"]), 0)

        # Check that grant data is included in the first result
        result = response.data["results"][0]
        content_object = result["content_object"]

        # Check that grant data is included
        self.assertIn("grant", content_object)
        grant_data = content_object["grant"]

        # Check that grant data has the expected fields
        self.assertIn("organization", grant_data)
        self.assertIn("amount", grant_data)
        self.assertIn("status", grant_data)
        self.assertIn("is_expired", grant_data)

    def test_grant_feed_caching(self):
        """Test that grant feed responses can be cached for early pages"""
        self.client.force_authenticate(self.user)

        # First request should populate cache
        response1 = self.client.get("/api/grant_feed/?page=1")
        self.assertEqual(response1.status_code, 200)

        # Second request should potentially use cache
        response2 = self.client.get("/api/grant_feed/?page=1")
        self.assertEqual(response2.status_code, 200)

        # Responses should be identical
        self.assertEqual(response1.data, response2.data)

    def test_grant_feed_includes_applications(self):
        """Test that grant feed includes application data with fundraise info"""

        # Create applicant users
        applicant1 = create_random_authenticated_user("applicant1")
        applicant2 = create_random_authenticated_user("applicant2")

        # Create preregistration posts for applications
        preregistration1 = create_post(
            created_by=applicant1,
            document_type=PREREGISTRATION,
            title="Preregistration 1",
        )
        preregistration2 = create_post(
            created_by=applicant2,
            document_type=PREREGISTRATION,
            title="Preregistration 2",
        )

        preregistration1.slug = "preregistration-1"
        preregistration1.save(update_fields=["slug"])

        # Create a fundraise on preregistration1's unified document
        fundraise = Fundraise.objects.create(
            created_by=applicant1,
            unified_document=preregistration1.unified_document,
            goal_amount=Decimal("10000.00"),
            goal_currency="USD",
            status=Fundraise.OPEN,
        )

        # Create applications
        GrantApplication.objects.create(
            grant=self.open_grant,
            preregistration_post=preregistration1,
            applicant=applicant1,
        )
        GrantApplication.objects.create(
            grant=self.open_grant,
            preregistration_post=preregistration2,
            applicant=applicant2,
        )

        self.client.force_authenticate(self.user)
        response = self.client.get("/api/grant_feed/")

        self.assertEqual(response.status_code, 200)
        results = response.data["results"]
        self.assertTrue(len(results) > 0)

        # Find the grant entry
        grant_entry = None
        for entry in results:
            if entry["content_object"]["id"] == self.open_post.id:
                grant_entry = entry
                break

        self.assertIsNotNone(grant_entry)
        grant_data = grant_entry["content_object"]["grant"]
        self.assertIn("applications", grant_data)
        self.assertEqual(grant_data["application_count"], 2)

        applications = grant_data["applications"]
        self.assertEqual(len(applications), 2)

        # Check application structure
        for app in applications:
            self.assertIn("applicant", app)
            self.assertIn("preregistration_post_id", app)
            self.assertIn("preregistration_post_slug", app)
            self.assertIn("fundraise", app)
            self.assertNotIn("created_date", app)
            self.assertNotIn("key_insight", app)

        # Check applicant structure using SlimAuthorSerializer
        applicant_data = applications[0]["applicant"]
        self.assertIn("id", applicant_data)
        self.assertIn("first_name", applicant_data)
        self.assertIn("last_name", applicant_data)
        self.assertIn("profile_image", applicant_data)
        self.assertIn("headline", applicant_data)
        self.assertNotIn("user", applicant_data)

        # Verify applicant IDs are correct
        applicant_ids = [app["applicant"]["id"] for app in applications]
        self.assertIn(applicant1.author_profile.id, applicant_ids)
        self.assertIn(applicant2.author_profile.id, applicant_ids)

        # Find the application with a fundraise (preregistration1)
        app_with_fundraise = next(
            app
            for app in applications
            if app["preregistration_post_id"] == preregistration1.id
        )
        self.assertEqual(
            app_with_fundraise["preregistration_post_slug"], "preregistration-1"
        )
        self.assertIsNotNone(app_with_fundraise["fundraise"])
        fr = app_with_fundraise["fundraise"]
        self.assertEqual(fr["id"], fundraise.id)
        self.assertEqual(fr["title"], "Preregistration 1")
        self.assertEqual(fr["goal_amount"]["usd"], 10000.0)
        self.assertNotIn("amount_raised", fr)
        self.assertNotIn("contributors", fr)
        self.assertNotIn("status", fr)

        # Find the application without a fundraise (preregistration2)
        app_without_fundraise = next(
            app
            for app in applications
            if app["preregistration_post_id"] == preregistration2.id
        )
        self.assertIsNone(app_without_fundraise["fundraise"])

    def test_grant_feed_empty_applications(self):
        """Test that grant feed handles grants with no applications"""
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/grant_feed/")

        self.assertEqual(response.status_code, 200)
        results = response.data["results"]
        self.assertTrue(len(results) > 0)

        # Find the grant entry
        grant_entry = None
        for entry in results:
            if entry["content_object"]["id"] == self.open_post.id:
                grant_entry = entry
                break

        self.assertIsNotNone(grant_entry)
        grant_data = grant_entry["content_object"]["grant"]
        self.assertIn("applications", grant_data)
        self.assertEqual(grant_data["application_count"], 0)

        # Should be empty list when no applications
        applications = grant_data["applications"]
        self.assertEqual(len(applications), 0)
        self.assertIsInstance(applications, list)

    def test_grant_feed_invalid_status_filter(self):
        """Test grant feed with invalid status filter"""
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/grant_feed/?status=INVALID")

        # Should return 200 but with no results (invalid status filter is ignored)
        self.assertEqual(response.status_code, 200)

    def test_grant_feed_filter_by_status_open(self):
        """Test grant feed filtering by OPEN status"""
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/grant_feed/?status=OPEN")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(
            response.data["results"][0]["content_object"]["title"], "Open Grant"
        )

    def test_grant_feed_filter_by_status_closed(self):
        """Test grant feed filtering by CLOSED status returns all inactive grants"""
        # Arrange
        self.client.force_authenticate(self.user)

        # Act
        response = self.client.get("/api/grant_feed/?status=CLOSED")

        # Assert - CLOSED filter returns both CLOSED and COMPLETED grants
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["results"]), 2)
        titles = [r["content_object"]["title"] for r in response.data["results"]]
        self.assertIn("Closed Grant", titles)
        self.assertIn("Completed Grant", titles)

    def test_grant_feed_filter_by_status_completed(self):
        """Test grant feed filtering by COMPLETED status returns all inactive grants"""
        # Arrange
        self.client.force_authenticate(self.user)

        # Act
        response = self.client.get("/api/grant_feed/?status=COMPLETED")

        # Assert - COMPLETED filter also returns both CLOSED and COMPLETED grants
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["results"]), 2)
        titles = [r["content_object"]["title"] for r in response.data["results"]]
        self.assertIn("Closed Grant", titles)
        self.assertIn("Completed Grant", titles)

    def test_grant_feed_expired_open_grant_appears_in_closed(self):
        """Test that an OPEN grant with expired end_date appears in CLOSED filter"""
        # Arrange
        expired_post = create_post(
            created_by=self.moderator, document_type=GRANT, title="Expired Open Grant"
        )
        Grant.objects.create(
            created_by=self.moderator,
            unified_document=expired_post.unified_document,
            amount=Decimal("25000.00"),
            currency="USD",
            organization="Expired Org",
            description="Expired but still OPEN status",
            status=Grant.OPEN,
            end_date=datetime.now(UTC) - timedelta(days=1),
        )
        self.client.force_authenticate(self.user)

        # Act
        open_response = self.client.get("/api/grant_feed/?status=OPEN")
        closed_response = self.client.get("/api/grant_feed/?status=CLOSED")

        # Assert - expired OPEN grant should NOT appear in OPEN filter
        open_titles = [
            r["content_object"]["title"] for r in open_response.data["results"]
        ]
        self.assertNotIn("Expired Open Grant", open_titles)

        # Assert - expired OPEN grant SHOULD appear in CLOSED filter
        closed_titles = [
            r["content_object"]["title"] for r in closed_response.data["results"]
        ]
        self.assertIn("Expired Open Grant", closed_titles)

    def test_grant_feed_filter_by_organization(self):
        """Test grant feed filtering by organization"""
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/grant_feed/?organization=NSF")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(
            response.data["results"][0]["content_object"]["title"], "Open Grant"
        )

    def test_organization_filter_bypasses_cache(self):
        """organization-filtered responses must not populate discovery cache keys."""
        # Arrange
        cache.clear()
        self.client.force_authenticate(self.user)
        public_key = (
            GrantFeedViewSet().get_cache_key(
                Request(APIRequestFactory().get("/api/grant_feed/")), "grants"
            )
            + ":public"
        )

        # Act
        response = self.client.get("/api/grant_feed/?organization=NSF")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(cache.get(public_key))

    def test_filters_by_funding_mechanism(self):
        """The funding_mechanism filter returns only that mechanism's grants."""
        # Arrange
        Grant.objects.filter(id=self.open_grant.id).update(
            funding_mechanism=Grant.AWARD
        )
        self.client.force_authenticate(self.user)
        # Caches the unfiltered page, which the filtered one must not reuse.
        self.client.get("/api/grant_feed/")

        # Act
        response = self.client.get("/api/grant_feed/?funding_mechanism=AWARD")

        # Assert
        self.assertEqual(response.status_code, 200)
        titles = [r["content_object"]["title"] for r in response.data["results"]]
        self.assertEqual(titles, ["Open Grant"])

    def test_grant_feed_filter_by_organization_partial_match(self):
        """Test grant feed filtering by organization with partial match"""
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/grant_feed/?organization=NS")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(
            response.data["results"][0]["content_object"]["title"], "Open Grant"
        )

    def test_grant_feed_multiple_filters(self):
        """Test grant feed with multiple filters"""
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/grant_feed/?status=OPEN&organization=NSF")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(
            response.data["results"][0]["content_object"]["title"], "Open Grant"
        )

    def test_grant_feed_no_grants(self):
        """Test grant feed with filters that return no results"""
        self.client.force_authenticate(self.user)
        response = self.client.get(
            "/api/grant_feed/?status=OPEN&organization=NONEXISTENT"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["results"]), 0)

    def test_ordering_validation(self):
        """
        Test that FundOrderingFilter handles different ordering scenarios correctly
        for grants.
        """
        from unittest.mock import Mock, patch

        from rest_framework.request import Request
        from rest_framework.test import APIRequestFactory

        from feed.filters import FundOrderingFilter

        filter_instance = FundOrderingFilter()
        factory = APIRequestFactory()
        mock_queryset = Mock()
        mock_view = Mock()

        # Setup view with ordering_fields and is_grant_view
        mock_view.ordering_fields = [
            "newest",
            "upvotes",
            "most_applicants",
            "amount_raised",
        ]
        mock_view.ordering = "newest"
        mock_view.is_grant_view = True

        # Test custom sorting (upvotes) - patch the specific sorting method
        request = factory.get("/?ordering=upvotes")
        drf_request = Request(request)
        with (
            patch.object(filter_instance, "_apply_upvotes_sorting") as mock_upvotes,
            patch.object(filter_instance, "_apply_include_ended_filter") as mock_filter,
        ):
            mock_filter.return_value = mock_queryset
            mock_upvotes.return_value = mock_queryset
            filter_instance.filter_queryset(drf_request, mock_queryset, mock_view)
            mock_upvotes.assert_called_once_with(
                mock_queryset, filter_instance._get_model_config(mock_view)
            )

        # Test newest sorting (default - no ordering param)
        request = factory.get("/")
        drf_request = Request(request)
        with (
            patch.object(filter_instance, "_apply_newest_sorting") as mock_newest,
            patch.object(filter_instance, "_apply_include_ended_filter") as mock_filter,
        ):
            mock_filter.return_value = mock_queryset
            mock_newest.return_value = mock_queryset
            filter_instance.filter_queryset(drf_request, mock_queryset, mock_view)
            # Check that it was called with queryset and model_config
            assert mock_newest.call_count == 1
            args = mock_newest.call_args[0]
            assert args[0] == mock_queryset
            assert "model_class" in args[1]  # model_config has model_class

        # Test with '-' prefix - should be stripped and work
        request = factory.get("/?ordering=-upvotes")
        drf_request = Request(request)
        with (
            patch.object(filter_instance, "_apply_upvotes_sorting") as mock_upvotes,
            patch.object(filter_instance, "_apply_include_ended_filter") as mock_filter,
        ):
            mock_filter.return_value = mock_queryset
            mock_upvotes.return_value = mock_queryset
            filter_instance.filter_queryset(drf_request, mock_queryset, mock_view)
            mock_upvotes.assert_called_once_with(
                mock_queryset, filter_instance._get_model_config(mock_view)
            )

    def test_ordering_validation_integration(self):
        """Test ordering validation through the actual grant feed API endpoint."""
        self.client.force_authenticate(self.user)

        # Test valid ordering
        response = self.client.get("/api/grant_feed/?ordering=upvotes")
        self.assertEqual(response.status_code, 200)

        # Test invalid ordering - should fall back to default (newest)
        response = self.client.get("/api/grant_feed/?ordering=invalid_field")
        self.assertEqual(response.status_code, 200)

        # Test with '-' prefix - should work
        response = self.client.get("/api/grant_feed/?ordering=-upvotes")
        self.assertEqual(response.status_code, 200)

    def test_created_by_filter_returns_grants_by_creator(self):
        """Test created_by filter returns only grants by specified user."""
        # Arrange
        self.client.force_authenticate(self.user)

        # Act
        response = self.client.get(f"/api/grant_feed/?created_by={self.moderator.id}")

        # Assert
        self.assertEqual(len(response.data["results"]), 3)

    def test_created_by_filter_returns_empty_for_non_creator(self):
        """Test created_by filter returns empty when user created no grants."""
        # Arrange
        self.client.force_authenticate(self.user)

        # Act
        response = self.client.get(f"/api/grant_feed/?created_by={self.user.id}")

        # Assert
        self.assertEqual(len(response.data["results"]), 0)

    def test_pending_and_declined_excluded_from_feed(self):
        """PENDING and DECLINED grants are excluded from the default feed."""
        # Arrange
        pending_post = create_post(
            created_by=self.moderator, document_type=GRANT, title="Pending Grant"
        )
        Grant.objects.create(
            created_by=self.moderator,
            unified_document=pending_post.unified_document,
            amount=Decimal("10000.00"),
            status=Grant.PENDING,
        )
        declined_post = create_post(
            created_by=self.moderator, document_type=GRANT, title="Declined Grant"
        )
        declined_post.unified_document.is_removed = True
        declined_post.unified_document.save()
        Grant.objects.create(
            created_by=self.moderator,
            unified_document=declined_post.unified_document,
            amount=Decimal("10000.00"),
            status=Grant.DECLINED,
        )
        self.client.force_authenticate(self.user)

        # Act
        response = self.client.get("/api/grant_feed/")

        # Assert
        titles = [r["content_object"]["title"] for r in response.data["results"]]
        self.assertNotIn("Pending Grant", titles)
        self.assertNotIn("Declined Grant", titles)
        self.assertEqual(len(titles), 3)

    def test_grant_posts_without_a_grant_excluded_from_feed(self):
        """A grant-type post with no Grant row stays out of the feed."""
        # Arrange
        create_post(
            created_by=self.moderator, document_type=GRANT, title="Grant-less RFP"
        )
        self.client.force_authenticate(self.user)

        # Act
        response = self.client.get("/api/grant_feed/")

        # Assert
        titles = [r["content_object"]["title"] for r in response.data["results"]]
        self.assertNotIn("Grant-less RFP", titles)
        self.assertEqual(len(titles), 3)

    def test_created_by_cache_key_isolates_per_user(self):
        """
        Cache key must differ by created_by so different users don't share results.
        """
        # Arrange - two grant creators with distinct grants
        user1 = create_random_authenticated_user("grant_creator_1")
        user2 = create_random_authenticated_user("grant_creator_2")

        user1_post = create_post(
            created_by=user1, document_type=GRANT, title="User1 Grant"
        )
        Grant.objects.create(
            created_by=user1,
            unified_document=user1_post.unified_document,
            amount=Decimal("1000.00"),
            currency="USD",
            organization="Org1",
            description="User1-owned grant",
            status=Grant.OPEN,
            end_date=datetime.now(UTC) + timedelta(days=30),
        )

        user2_post = create_post(
            created_by=user2, document_type=GRANT, title="User2 Grant"
        )
        Grant.objects.create(
            created_by=user2,
            unified_document=user2_post.unified_document,
            amount=Decimal("2000.00"),
            currency="USD",
            organization="Org2",
            description="User2-owned grant",
            status=Grant.OPEN,
            end_date=datetime.now(UTC) + timedelta(days=30),
        )

        self.client.force_authenticate(self.user)

        # Act - populate cache with user1's grants, then request user2's grants
        user1_response = self.client.get(f"/api/grant_feed/?created_by={user1.id}")
        user2_response = self.client.get(f"/api/grant_feed/?created_by={user2.id}")

        # Assert - each creator's query returns only their own grants (no cache bleed)
        user1_titles = [
            r["content_object"]["title"] for r in user1_response.data["results"]
        ]
        user2_titles = [
            r["content_object"]["title"] for r in user2_response.data["results"]
        ]
        self.assertEqual(user1_titles, ["User1 Grant"])
        self.assertEqual(user2_titles, ["User2 Grant"])

    def test_invalidate_grant_feed_cache_clears_created_by_entries(self):
        """invalidate clears unfiltered, status, and per-creator cache entries."""
        # Arrange
        from feed.views.grant_cache_mixin import GrantCacheMixin

        user1 = create_random_authenticated_user("invalidate_creator_1")
        user1_post = create_post(
            created_by=user1, document_type=GRANT, title="User1 Grant"
        )
        Grant.objects.create(
            created_by=user1,
            unified_document=user1_post.unified_document,
            amount=Decimal("1000.00"),
            currency="USD",
            organization="Org1",
            description="User1-owned grant",
            status=Grant.OPEN,
            end_date=datetime.now(UTC) + timedelta(days=30),
        )
        self.client.force_authenticate(self.user)

        # Populate caches: unfiltered, status-filtered, and created_by-filtered
        unfiltered_response = self.client.get("/api/grant_feed/")
        status_response = self.client.get("/api/grant_feed/?status=OPEN")
        filtered_response = self.client.get(f"/api/grant_feed/?created_by={user1.id}")
        self.assertEqual(unfiltered_response.status_code, 200)
        self.assertEqual(status_response.status_code, 200)
        self.assertEqual(filtered_response.status_code, 200)

        self.assertIsNotNone(cache.get(_public_cache_key()))
        self.assertIsNotNone(cache.get(_public_cache_key({"status": "OPEN"})))
        self.assertIsNotNone(cache.get(_public_cache_key({"created_by": user1.id})))

        # Act
        with (
            patch("feed.tasks.warm_grant_feed_cache.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            GrantCacheMixin.invalidate_grant_feed_cache()

        # Assert - the keys the view builds now miss all cached entries
        self.assertIsNone(cache.get(_public_cache_key()))
        self.assertIsNone(cache.get(_public_cache_key({"status": "OPEN"})))
        self.assertIsNone(cache.get(_public_cache_key({"created_by": user1.id})))

    def test_unapproved_proposals_excluded_from_applications(self):
        """Only approved proposals should appear in grant application lists."""
        # Arrange
        applicant1 = create_random_authenticated_user("app_removed_1")
        applicant2 = create_random_authenticated_user("app_removed_2")
        applicant3 = create_random_authenticated_user("app_pending_3")
        post1 = create_post(
            created_by=applicant1, document_type=PREREGISTRATION, title="Visible"
        )
        post2 = create_post(
            created_by=applicant2, document_type=PREREGISTRATION, title="Removed"
        )
        post3 = create_post(
            created_by=applicant3, document_type=PREREGISTRATION, title="Pending"
        )
        GrantApplication.objects.create(
            grant=self.open_grant, preregistration_post=post1, applicant=applicant1
        )
        GrantApplication.objects.create(
            grant=self.open_grant, preregistration_post=post2, applicant=applicant2
        )
        GrantApplication.objects.create(
            grant=self.open_grant, preregistration_post=post3, applicant=applicant3
        )
        post2.unified_document.is_removed = True
        post2.unified_document.save()
        post3.unified_document.status = ResearchhubUnifiedDocument.PENDING
        post3.unified_document.save(update_fields=["status"])
        self.client.force_authenticate(self.user)

        # Act
        response = self.client.get("/api/grant_feed/")

        # Assert
        grant_entry = next(
            e
            for e in response.data["results"]
            if e["content_object"]["id"] == self.open_post.id
        )
        applications = grant_entry["content_object"]["grant"]["applications"]
        self.assertEqual(len(applications), 1)
        self.assertEqual(applications[0]["preregistration_post_id"], post1.id)

    def test_most_applicants_sorting_excludes_unapproved(self):
        """most_applicants ordering must only count approved proposals."""
        # Arrange
        applicant = create_random_authenticated_user("sort_applicant")
        visible = create_post(
            created_by=applicant, document_type=PREREGISTRATION, title="Visible"
        )
        removed = create_post(
            created_by=applicant, document_type=PREREGISTRATION, title="Removed"
        )
        pending = create_post(
            created_by=applicant, document_type=PREREGISTRATION, title="Pending"
        )
        GrantApplication.objects.create(
            grant=self.closed_grant, preregistration_post=visible, applicant=applicant
        )
        # Unapproved proposals go on the other closed-group grant, so the
        # comparison isn't decided by open-first.
        GrantApplication.objects.create(
            grant=self.completed_grant,
            preregistration_post=removed,
            applicant=applicant,
        )
        GrantApplication.objects.create(
            grant=self.completed_grant,
            preregistration_post=pending,
            applicant=applicant,
        )
        removed.unified_document.is_removed = True
        removed.unified_document.save(update_fields=["is_removed"])
        pending.unified_document.status = ResearchhubUnifiedDocument.PENDING
        pending.unified_document.save(update_fields=["status"])
        self.client.force_authenticate(self.user)

        # Act
        response = self.client.get("/api/grant_feed/?ordering=-most_applicants")

        # Assert - closed_grant (1 visible) ranks above the unapproved-only grant
        titles = [r["content_object"]["title"] for r in response.data["results"]]
        self.assertLess(titles.index("Closed Grant"), titles.index("Completed Grant"))

    def test_invalidate_if_grant_linked(self):
        """invalidate_if_grant_linked clears cache for grant-linked docs only."""
        from feed.views.grant_cache_mixin import GrantCacheMixin

        # Arrange
        applicant = create_random_authenticated_user("cache_applicant")
        proposal = create_post(
            created_by=applicant, document_type=PREREGISTRATION, title="Proposal"
        )
        unrelated = create_post(
            created_by=self.user, document_type=PREREGISTRATION, title="Unrelated"
        )
        GrantApplication.objects.create(
            grant=self.open_grant, preregistration_post=proposal, applicant=applicant
        )
        self.client.force_authenticate(self.user)
        self.client.get("/api/grant_feed/")
        self.assertIsNotNone(cache.get(_public_cache_key()))

        # Act + Assert — unrelated doc does not clear cache
        with (
            patch("feed.tasks.warm_grant_feed_cache.delay"),
            patch("feed.tasks.warm_funding_feed_cache.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            GrantCacheMixin.invalidate_if_grant_linked(unrelated.unified_document)
        self.assertIsNotNone(cache.get(_public_cache_key()))

        # Act + Assert — grant-linked doc clears cache
        with (
            patch("feed.tasks.warm_grant_feed_cache.delay"),
            patch("feed.tasks.warm_funding_feed_cache.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            GrantCacheMixin.invalidate_if_grant_linked(proposal.unified_document)
        self.assertIsNone(cache.get(_public_cache_key()))

    def test_viewer_segment_cache_isolates_private_applications(self):
        """Grant owner populates :viewer-{id} cache; anonymous :public has no leak."""
        from django.contrib.auth.models import AnonymousUser

        from feed.cache_segment import get_feed_cache_segment

        # Arrange
        grant_owner = create_random_authenticated_user("cache_iso_owner")
        applicant = create_random_authenticated_user("cache_iso_applicant")
        grant_post = create_post(
            created_by=grant_owner, document_type=GRANT, title="Cache Iso Grant"
        )
        grant = Grant.objects.create(
            created_by=grant_owner,
            unified_document=grant_post.unified_document,
            amount=Decimal("5000.00"),
            currency="USD",
            organization="NSF",
            description="Grant for cache test",
            status=Grant.OPEN,
            end_date=datetime.now(UTC) + timedelta(days=30),
        )
        public_post = create_post(
            created_by=applicant, document_type=PREREGISTRATION, title="Public App"
        )
        private_post = create_post(
            created_by=applicant, document_type=PREREGISTRATION, title="Private App"
        )
        private_post.unified_document.is_public = False
        private_post.unified_document.save()
        GrantApplication.objects.create(
            grant=grant, preregistration_post=public_post, applicant=applicant
        )
        GrantApplication.objects.create(
            grant=grant, preregistration_post=private_post, applicant=applicant
        )
        cache.clear()

        # Act - grant owner hits feed first (viewer segment)
        self.client.force_authenticate(grant_owner)
        owner_response = self.client.get("/api/grant_feed/")

        # Assert - owner sees both applications
        self.assertEqual(owner_response.status_code, 200)
        grant_entry = next(
            e
            for e in owner_response.data["results"]
            if e["content_object"]["id"] == grant_post.id
        )
        owner_app_ids = {
            app["preregistration_post_id"]
            for app in grant_entry["content_object"]["grant"]["applications"]
        }
        self.assertIn(public_post.id, owner_app_ids)
        self.assertIn(private_post.id, owner_app_ids)

        view = GrantFeedViewSet()
        factory = APIRequestFactory()
        owner_request = Request(factory.get("/api/grant_feed/"))
        owner_request.user = grant_owner
        owner_suffix = get_feed_cache_segment(owner_request, supports_private=True)
        viewer_key = view.get_cache_key(owner_request, "grants") + owner_suffix
        self.assertIsNotNone(cache.get(viewer_key))

        anon_request = Request(factory.get("/api/grant_feed/"))
        anon_request.user = AnonymousUser()
        public_suffix = get_feed_cache_segment(anon_request, supports_private=True)
        public_key = view.get_cache_key(anon_request, "grants") + public_suffix
        self.assertNotEqual(viewer_key, public_key)

        # Act - anonymous uses separate public cache entry
        self.client.logout()
        anon_response = self.client.get("/api/grant_feed/")

        # Assert - anonymous does not see private application
        self.assertEqual(anon_response.status_code, 200)
        anon_grant_entry = next(
            e
            for e in anon_response.data["results"]
            if e["content_object"]["id"] == grant_post.id
        )
        anon_app_ids = {
            app["preregistration_post_id"]
            for app in anon_grant_entry["content_object"]["grant"]["applications"]
        }
        self.assertIn(public_post.id, anon_app_ids)
        self.assertNotIn(private_post.id, anon_app_ids)
