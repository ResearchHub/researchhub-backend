import uuid
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.request import Request
from rest_framework.test import APIClient, APIRequestFactory

from discussion.models import Vote
from feed.views.funding_feed_view import FundingFeedViewSet
from hub.models import Hub
from purchase.related_models.constants.currency import USD
from purchase.related_models.constants.rsc_exchange_currency import COIN_GECKO
from purchase.related_models.fundraise_model import Fundraise
from purchase.related_models.grant_application_model import GrantApplication
from purchase.related_models.grant_model import Grant
from purchase.related_models.purchase_model import Purchase
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from purchase.related_models.usd_fundraise_contribution_model import (
    UsdFundraiseContribution,
)
from reputation.models import Escrow
from researchhub_comment.constants.rh_comment_content_types import QUILL_EDITOR
from researchhub_comment.constants.rh_comment_thread_types import (
    GENERIC_COMMENT,
    PEER_REVIEW,
)
from researchhub_comment.models import RhCommentModel, RhCommentThreadModel
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
)
from researchhub_document.related_models.researchhub_post_model import ResearchhubPost
from researchhub_document.related_models.researchhub_unified_document_model import (
    ResearchhubUnifiedDocument,
)
from review.models import Review
from utils.test_helpers import AWSMockTestCase

User = get_user_model()


class FundingFeedViewSetTests(AWSMockTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()

        cls.user = User.objects.create_user(
            username="testuser", password=uuid.uuid4().hex
        )
        cls.unified_document = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        cls.hub = Hub.objects.create(
            name="Test Hub",
        )

        # Create a preregistration post
        cls.post = ResearchhubPost.objects.create(
            title="Test Preregistration",
            created_by=cls.user,
            document_type=PREREGISTRATION,
            renderable_text="This is a test preregistration post",
            slug="test-preregistration",
            unified_document=cls.unified_document,
            created_date=timezone.now(),
            score=11,
        )

        # Create another user and their content for testing
        cls.other_user = User.objects.create_user(
            username="otheruser", password=uuid.uuid4().hex
        )
        cls.other_unified_document = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        cls.other_hub = Hub.objects.create(name="Other Hub")
        cls.other_unified_document.hubs.add(cls.other_hub)

        # Create another preregistration post
        cls.other_post = ResearchhubPost.objects.create(
            title="Other Preregistration",
            created_by=cls.other_user,
            document_type=PREREGISTRATION,
            renderable_text="This is another test preregistration post",
            slug="other-preregistration",
            unified_document=cls.other_unified_document,
            created_date=timezone.now(),
        )

        # Create a grant for testing applications
        cls.grant = Grant.objects.create(
            created_by=cls.user,
            unified_document=cls.unified_document,
            amount=1000,
            currency=USD,
            organization="Test Organization",
            description="Test grant description",
            status=Grant.OPEN,
        )

        # Create a non-preregistration post (should not appear in feed)
        cls.non_preregistration_document = ResearchhubUnifiedDocument.objects.create(
            document_type="DISCUSSION"
        )
        cls.non_preregistration_post = ResearchhubPost.objects.create(
            title="Discussion Post",
            created_by=cls.user,
            document_type="DISCUSSION",
            renderable_text="This is a discussion post, not a preregistration",
            slug="discussion-post",
            unified_document=cls.non_preregistration_document,
            created_date=timezone.now(),
        )

        # Create a removed document (should not appear in feed)
        cls.removed_document = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION, is_removed=True
        )
        cls.removed_post = ResearchhubPost.objects.create(
            title="Removed Preregistration",
            created_by=cls.user,
            document_type=PREREGISTRATION,
            renderable_text="This is a removed preregistration post",
            slug="removed-preregistration",
            unified_document=cls.removed_document,
            created_date=timezone.now(),
        )

        # Create an exchange rate for converting currency
        cls.exchange_rate = RscExchangeRate.objects.create(
            price_source=COIN_GECKO,
            rate=3.0,
            real_rate=3.0,
            target_currency=USD,
        )

        # Create fundraises for testing the fundraise_status filter
        # Create an open fundraise for the first post
        cls.escrow1 = Escrow.objects.create(
            amount_holding=0,
            hold_type=Escrow.FUNDRAISE,
            created_by=cls.user,
            content_type=ContentType.objects.get_for_model(ResearchhubUnifiedDocument),
            object_id=cls.unified_document.id,
        )
        cls.open_fundraise = Fundraise.objects.create(
            created_by=cls.user,
            unified_document=cls.unified_document,
            escrow=cls.escrow1,
            status=Fundraise.OPEN,
            goal_amount=100,
        )

        # Create a completed fundraise for the second post
        cls.escrow2 = Escrow.objects.create(
            amount_holding=0,
            hold_type=Escrow.FUNDRAISE,
            created_by=cls.other_user,
            content_type=ContentType.objects.get_for_model(ResearchhubUnifiedDocument),
            object_id=cls.other_unified_document.id,
        )
        cls.closed_fundraise = Fundraise.objects.create(
            created_by=cls.other_user,
            unified_document=cls.other_unified_document,
            escrow=cls.escrow2,
            status=Fundraise.COMPLETED,
            goal_amount=100,
        )

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)
        cache.clear()

    def test_delete_is_not_allowed_for_anonymous_users(self) -> None:
        """Verify the public funding feed cannot delete its backing posts."""
        # Arrange
        self.client.force_authenticate(user=None)

        # Act
        response = self.client.delete(f"/api/funding_feed/{self.post.id}/")

        # Assert
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertTrue(ResearchhubPost.objects.filter(id=self.post.id).exists())

    def test_list_funding_feed(self):
        """Test that funding feed only returns preregistration posts"""
        url = reverse("funding_feed-list")
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Should only include non-removed preregistration posts (2 posts)
        self.assertEqual(len(response.data["results"]), 2)

        self.assertEqual(response.data["results"][0]["content_type"], "RESEARCHHUBPOST")

        post_ids = [item["content_object"]["id"] for item in response.data["results"]]

        self.assertIn(self.post.id, post_ids)
        self.assertIn(self.other_post.id, post_ids)

        # Verify non-preregistration and removed posts are not included
        self.assertNotIn(self.non_preregistration_post.id, post_ids)
        self.assertNotIn(self.removed_post.id, post_ids)

    def test_pending_preregistration_excluded_from_funding_feed(self):
        """Preregistrations awaiting moderation must not appear in the feed."""
        pending_document = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION,
            status=ResearchhubUnifiedDocument.PENDING,
        )
        pending_post = ResearchhubPost.objects.create(
            title="Pending Preregistration",
            created_by=self.user,
            document_type=PREREGISTRATION,
            renderable_text="This preregistration is awaiting moderation",
            slug="pending-preregistration",
            unified_document=pending_document,
            created_date=timezone.now(),
        )

        url = reverse("funding_feed-list")
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        post_ids = [item["content_object"]["id"] for item in response.data["results"]]
        self.assertNotIn(pending_post.id, post_ids)
        self.assertIn(self.post.id, post_ids)

    @patch("feed.views.funding_feed_view.cache")
    def test_funding_feed_cache(self, mock_cache):
        """Test caching functionality for funding feed"""
        # No cache on first request
        mock_cache.get.return_value = None

        url = reverse("funding_feed-list")
        anonymous_client = APIClient()
        response = anonymous_client.get(url)

        self.assertTrue(mock_cache.get.called)
        self.assertTrue(mock_cache.set.called)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 2)

        # Return a "cached" response on second request
        mock_cache.get.return_value = mock_cache.set.call_args[0][1]
        mock_cache.set.reset_mock()

        response2 = anonymous_client.get(url)

        self.assertTrue(mock_cache.get.called)
        self.assertFalse(mock_cache.set.called)

        self.assertEqual(response2.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response2.data["results"]), 2)
        self.assertEqual(response.data["results"], response2.data["results"])

    def test_add_user_votes_and_metrics(self):
        """Test that user votes and metrics are added to response data"""
        # Create a vote for the post
        post_content_type = ContentType.objects.get_for_model(ResearchhubPost)
        vote = Vote.objects.create(
            created_by=self.user,
            object_id=self.post.id,
            content_type=post_content_type,
            vote_type=Vote.UPVOTE,
        )

        url = reverse("funding_feed-list")
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Find the post in the response
        post_data = None
        for item in response.data["results"]:
            if item["content_object"]["id"] == self.post.id:
                post_data = item
                break

        self.assertIsNotNone(post_data)
        self.assertIn("user_vote", post_data)
        self.assertEqual(post_data["user_vote"]["id"], vote.id)  # NOSONAR

        self.assertIn("metrics", post_data)
        self.assertEqual(post_data["metrics"]["votes"], 11)

        # Use the integer value for the vote type, as that's what gets serialized
        vote_type = post_data["user_vote"]["vote_type"]
        self.assertEqual(vote_type, 1)  # 1 corresponds to UPVOTE

    @patch("feed.views.funding_feed_view.cache")
    def test_authenticated_request_uses_cache_with_votes_applied(self, mock_cache):
        """Authenticated viewers reuse the cached payload, then get votes layered on."""
        post_content_type = ContentType.objects.get_for_model(ResearchhubPost)
        vote = Vote.objects.create(
            created_by=self.user,
            object_id=self.post.id,
            content_type=post_content_type,
            vote_type=Vote.UPVOTE,
        )

        # Cached payload is built without per-viewer votes.
        cached_response = {
            "results": [
                {
                    "id": self.post.id,
                    "content_type": "RESEARCHHUBPOST",
                    "content_object": {
                        "id": self.post.id,
                        "title": self.post.title,
                    },
                }
            ],
            "count": 1,
            "next": None,
            "previous": None,
        }
        mock_cache.get.return_value = cached_response

        url = reverse("funding_feed-list")
        response = self.client.get(url)

        self.assertTrue(mock_cache.get.called)
        self.assertFalse(mock_cache.set.called)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        post_data = next(
            item
            for item in response.data["results"]
            if item["content_object"]["id"] == self.post.id
        )
        self.assertIn("user_vote", post_data)
        self.assertEqual(post_data["user_vote"]["id"], vote.id)

    @patch("feed.views.funding_feed_view.cache")
    def test_cached_payload_is_user_agnostic(self, mock_cache):
        """The payload written to cache must not contain viewer-specific votes.

        Snapshot the value at cache.set time — the real Django cache serializes
        on write, so subsequent in-place mutation of response_data (to add
        votes for the requester) doesn't leak into what other viewers see.
        """
        import copy

        post_content_type = ContentType.objects.get_for_model(ResearchhubPost)
        Vote.objects.create(
            created_by=self.user,
            object_id=self.post.id,
            content_type=post_content_type,
            vote_type=Vote.UPVOTE,
        )

        mock_cache.get.return_value = None
        captured = {}

        def capture_set(key, value, timeout=None):
            captured["payload"] = copy.deepcopy(value)

        mock_cache.set.side_effect = capture_set

        url = reverse("funding_feed-list")
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(mock_cache.set.called)
        for item in captured["payload"]["results"]:
            self.assertNotIn("user_vote", item)

    def test_get_cache_key(self):
        """Base cache key from get_cache_key(); list() appends viewer segment suffix."""
        from feed.cache_segment import get_feed_cache_segment
        from feed.views.funding_feed_view import FundingFeedViewSet

        # Create viewset instance and configure it
        viewset = FundingFeedViewSet()
        viewset.pagination_class = type(
            "MockPagination",
            (),
            {"page_size_query_param": "page_size", "page_size": 20},
        )

        # Test with anonymous user
        request_factory = APIRequestFactory()

        # Anonymous user
        request = request_factory.get("/api/funding_feed/")
        request = Request(request)

        # Use a mock user for the anonymous case
        anon_user = MagicMock()
        anon_user.is_authenticated = False
        anon_user.id = None
        request.user = anon_user

        cache_key = viewset.get_cache_key(request, "funding")
        self.assertEqual(cache_key, "funding_feed:popular:all:all:none:1-20")

        suffix = get_feed_cache_segment(request, supports_private=True)
        self.assertEqual(suffix, ":public")
        self.assertEqual(
            cache_key + suffix,
            "funding_feed:popular:all:all:none:1-20:public",
        )

        # Authenticated user
        request = request_factory.get("/api/funding_feed/")
        request = Request(request)

        # For authenticated user tests, create a mock that wraps the real user
        mock_user = MagicMock()
        mock_user.is_authenticated = True
        mock_user.id = self.user.id
        request.user = mock_user

        cache_key = viewset.get_cache_key(request, "funding")
        self.assertEqual(cache_key, "funding_feed:popular:all:all:none:1-20")

        # Custom page and page size
        request = request_factory.get("/api/funding_feed/?page=3&page_size=10")
        request = Request(request)
        request.user = mock_user

        cache_key = viewset.get_cache_key(request, "funding")
        self.assertEqual(cache_key, "funding_feed:popular:all:all:none:3-10")

    def test_preregistration_post_only(self):
        """Test that funding feed only returns preregistration posts"""
        response = self.client.get(reverse("funding_feed-list"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        results = response.data["results"]
        content_types = [result["content_type"] for result in results]

        # All returned items should be ResearchhubPost
        for content_type in content_types:
            self.assertEqual(content_type, "RESEARCHHUBPOST")

        # All returned items should be preregistration posts
        result_ids = [int(result["content_object"]["id"]) for result in results]
        for post_id in result_ids:
            post = ResearchhubPost.objects.get(id=post_id)
            self.assertEqual(post.document_type, PREREGISTRATION)

        # Discussion post should not be included
        self.assertNotIn(self.non_preregistration_post.id, result_ids)

    def test_fundraise_status_filter(self):
        """Test filtering feed by fundraise status"""
        # Test each filter option to ensure they can be passed without errors

        # Test filtering by OPEN status
        url = reverse("funding_feed-list") + "?fundraise_status=OPEN"
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(
            response.data["results"][0]["content_object"]["id"], self.post.id
        )

        # Test filtering by CLOSED status
        url = reverse("funding_feed-list") + "?fundraise_status=CLOSED"
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(
            response.data["results"][0]["content_object"]["id"], self.other_post.id
        )

    def test_open_fundraise_sorting(self):
        """
        Test that OPEN fundraises are sorted by created_date descending (newest first)
        """
        # Arrange
        today = timezone.now()

        oldest_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        oldest_post = ResearchhubPost.objects.create(
            title="Oldest Post",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=oldest_doc,
        )
        ResearchhubPost.objects.filter(id=oldest_post.id).update(
            created_date=today - timezone.timedelta(days=10)
        )

        newest_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        newest_post = ResearchhubPost.objects.create(
            title="Newest Post",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=newest_doc,
        )
        ResearchhubPost.objects.filter(id=newest_post.id).update(
            created_date=today - timezone.timedelta(days=1)
        )

        escrow_oldest = Escrow.objects.create(
            amount_holding=0,
            hold_type=Escrow.FUNDRAISE,
            created_by=self.user,
            content_type=ContentType.objects.get_for_model(ResearchhubUnifiedDocument),
            object_id=oldest_doc.id,
        )
        escrow_newest = Escrow.objects.create(
            amount_holding=0,
            hold_type=Escrow.FUNDRAISE,
            created_by=self.user,
            content_type=ContentType.objects.get_for_model(ResearchhubUnifiedDocument),
            object_id=newest_doc.id,
        )

        Fundraise.objects.create(
            created_by=self.user,
            unified_document=oldest_doc,
            escrow=escrow_oldest,
            status=Fundraise.OPEN,
            goal_amount=100,
            end_date=today + timezone.timedelta(days=30),
        )
        Fundraise.objects.create(
            created_by=self.user,
            unified_document=newest_doc,
            escrow=escrow_newest,
            status=Fundraise.OPEN,
            goal_amount=100,
            end_date=today + timezone.timedelta(days=30),
        )

        # Act
        url = reverse("funding_feed-list") + "?fundraise_status=OPEN&ordering=newest"
        response = self.client.get(url)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        post_ids = [item["content_object"]["id"] for item in response.data["results"]]
        self.assertLess(post_ids.index(newest_post.id), post_ids.index(oldest_post.id))

    def test_closed_fundraise_sorting(self):
        """
        Test that CLOSED fundraises are sorted by created_date descending (newest first)
        """
        # Arrange
        today = timezone.now()

        oldest_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        oldest_post = ResearchhubPost.objects.create(
            title="Oldest Closed Post",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=oldest_doc,
        )
        ResearchhubPost.objects.filter(id=oldest_post.id).update(
            created_date=today - timezone.timedelta(days=30)
        )

        newest_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        newest_post = ResearchhubPost.objects.create(
            title="Newest Closed Post",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=newest_doc,
        )
        ResearchhubPost.objects.filter(id=newest_post.id).update(
            created_date=today - timezone.timedelta(days=3)
        )

        escrow_oldest = Escrow.objects.create(
            amount_holding=0,
            hold_type=Escrow.FUNDRAISE,
            created_by=self.user,
            content_type=ContentType.objects.get_for_model(ResearchhubUnifiedDocument),
            object_id=oldest_doc.id,
        )
        escrow_newest = Escrow.objects.create(
            amount_holding=0,
            hold_type=Escrow.FUNDRAISE,
            created_by=self.user,
            content_type=ContentType.objects.get_for_model(ResearchhubUnifiedDocument),
            object_id=newest_doc.id,
        )

        Fundraise.objects.create(
            created_by=self.user,
            unified_document=oldest_doc,
            escrow=escrow_oldest,
            status=Fundraise.COMPLETED,
            goal_amount=100,
            end_date=today - timezone.timedelta(days=30),
        )
        Fundraise.objects.create(
            created_by=self.user,
            unified_document=newest_doc,
            escrow=escrow_newest,
            status=Fundraise.COMPLETED,
            goal_amount=100,
            end_date=today - timezone.timedelta(days=3),
        )

        # Act
        url = reverse("funding_feed-list") + "?fundraise_status=CLOSED"
        response = self.client.get(url)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        post_ids = [item["content_object"]["id"] for item in response.data["results"]]
        self.assertLess(post_ids.index(newest_post.id), post_ids.index(oldest_post.id))

    def test_all_fundraise_conditional_sorting(self):
        """
        Test open fundraises appear before closed, both sorted by created_date
        descending
        """
        # Arrange
        today = timezone.now()

        older_open_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        older_open_post = ResearchhubPost.objects.create(
            title="Older Open Post",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=older_open_doc,
        )
        ResearchhubPost.objects.filter(id=older_open_post.id).update(
            created_date=today - timezone.timedelta(days=5)
        )

        newer_open_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        newer_open_post = ResearchhubPost.objects.create(
            title="Newer Open Post",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=newer_open_doc,
        )
        ResearchhubPost.objects.filter(id=newer_open_post.id).update(
            created_date=today - timezone.timedelta(days=1)
        )

        newer_closed_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        newer_closed_post = ResearchhubPost.objects.create(
            title="Newer Closed Post",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=newer_closed_doc,
        )
        ResearchhubPost.objects.filter(id=newer_closed_post.id).update(
            created_date=today - timezone.timedelta(days=2)
        )

        older_closed_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        older_closed_post = ResearchhubPost.objects.create(
            title="Older Closed Post",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=older_closed_doc,
        )
        ResearchhubPost.objects.filter(id=older_closed_post.id).update(
            created_date=today - timezone.timedelta(days=10)
        )

        escrow_older_open = Escrow.objects.create(
            amount_holding=0,
            hold_type=Escrow.FUNDRAISE,
            created_by=self.user,
            content_type=ContentType.objects.get_for_model(ResearchhubUnifiedDocument),
            object_id=older_open_doc.id,
        )
        escrow_newer_open = Escrow.objects.create(
            amount_holding=0,
            hold_type=Escrow.FUNDRAISE,
            created_by=self.user,
            content_type=ContentType.objects.get_for_model(ResearchhubUnifiedDocument),
            object_id=newer_open_doc.id,
        )
        escrow_newer_closed = Escrow.objects.create(
            amount_holding=0,
            hold_type=Escrow.FUNDRAISE,
            created_by=self.user,
            content_type=ContentType.objects.get_for_model(ResearchhubUnifiedDocument),
            object_id=newer_closed_doc.id,
        )
        escrow_older_closed = Escrow.objects.create(
            amount_holding=0,
            hold_type=Escrow.FUNDRAISE,
            created_by=self.user,
            content_type=ContentType.objects.get_for_model(ResearchhubUnifiedDocument),
            object_id=older_closed_doc.id,
        )

        Fundraise.objects.create(
            created_by=self.user,
            unified_document=older_open_doc,
            escrow=escrow_older_open,
            status=Fundraise.OPEN,
            goal_amount=100,
            end_date=today + timezone.timedelta(days=30),
        )
        Fundraise.objects.create(
            created_by=self.user,
            unified_document=newer_open_doc,
            escrow=escrow_newer_open,
            status=Fundraise.OPEN,
            goal_amount=100,
            end_date=today + timezone.timedelta(days=30),
        )
        Fundraise.objects.create(
            created_by=self.user,
            unified_document=newer_closed_doc,
            escrow=escrow_newer_closed,
            status=Fundraise.COMPLETED,
            goal_amount=100,
            end_date=today - timezone.timedelta(days=3),
        )
        Fundraise.objects.create(
            created_by=self.user,
            unified_document=older_closed_doc,
            escrow=escrow_older_closed,
            status=Fundraise.COMPLETED,
            goal_amount=100,
            end_date=today - timezone.timedelta(days=30),
        )

        # Act
        url = reverse("funding_feed-list") + "?ordering=newest"
        response = self.client.get(url)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        post_ids = [item["content_object"]["id"] for item in response.data["results"]]

        all_open_ids = [older_open_post.id, newer_open_post.id, self.post.id]
        all_closed_ids = [
            newer_closed_post.id,
            older_closed_post.id,
            self.other_post.id,
        ]

        last_open_idx = max(post_ids.index(pid) for pid in all_open_ids)
        first_closed_idx = min(post_ids.index(pid) for pid in all_closed_ids)
        self.assertLess(last_open_idx, first_closed_idx)

        self.assertLess(
            post_ids.index(newer_open_post.id), post_ids.index(older_open_post.id)
        )
        self.assertLess(
            post_ids.index(newer_closed_post.id), post_ids.index(older_closed_post.id)
        )

    def test_grant_id_filter(self):
        """Test filtering funding feed by grant_id parameter"""
        # Create a grant and grant unified document
        from researchhub_document.related_models.constants.document_type import GRANT

        grant_doc = ResearchhubUnifiedDocument.objects.create(document_type=GRANT)
        ResearchhubPost.objects.create(
            title="Test Grant",
            created_by=self.user,
            document_type=GRANT,
            unified_document=grant_doc,
            created_date=timezone.now(),
        )

        grant = Grant.objects.create(
            created_by=self.user,
            unified_document=grant_doc,
            amount=50000.00,
            currency="USD",
            organization="Test Foundation",
            description="Test grant description",
            status=Grant.OPEN,
        )

        # Create a grant application linking the grant to our preregistration post
        GrantApplication.objects.create(
            grant=grant, preregistration_post=self.post, applicant=self.user
        )

        pending_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION,
            status=ResearchhubUnifiedDocument.PENDING,
        )
        pending_post = ResearchhubPost.objects.create(
            title="Pending Grant Application",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=pending_doc,
            created_date=timezone.now(),
        )
        GrantApplication.objects.create(
            grant=grant, preregistration_post=pending_post, applicant=self.user
        )

        # Create another preregistration post without grant application
        other_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        ResearchhubPost.objects.create(
            title="Other Preregistration",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=other_doc,
            created_date=timezone.now(),
        )

        # Test filtering by grant_id
        url = reverse("funding_feed-list") + f"?grant_id={grant.id}"
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 1)

        # Should only return the approved post that applied to this grant
        returned_post_id = response.data["results"][0]["content_object"]["id"]
        self.assertEqual(returned_post_id, self.post.id)

    def test_grant_id_filter_no_applications(self):
        """Test grant_id filter when grant has no applications"""
        from researchhub_document.related_models.constants.document_type import GRANT

        grant_doc = ResearchhubUnifiedDocument.objects.create(document_type=GRANT)
        grant = Grant.objects.create(
            created_by=self.user,
            unified_document=grant_doc,
            amount=25000.00,
            currency="USD",
            organization="Empty Grant Foundation",
            description="Grant with no applications",
            status=Grant.OPEN,
        )

        # Filter by grant that has no applications
        url = reverse("funding_feed-list") + f"?grant_id={grant.id}"
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 0)

    def test_grant_id_filter_disables_caching(self):
        """Test that grant_id filter disables caching"""
        from researchhub_document.related_models.constants.document_type import GRANT

        grant_doc = ResearchhubUnifiedDocument.objects.create(document_type=GRANT)
        grant = Grant.objects.create(
            created_by=self.user,
            unified_document=grant_doc,
            amount=20000.00,
            currency="USD",
            organization="Cache Test Foundation",
            description="Test grant for cache behavior",
            status=Grant.OPEN,
        )

        GrantApplication.objects.create(
            grant=grant, preregistration_post=self.post, applicant=self.user
        )

        # Clear cache before test
        cache.clear()

        # Make request with grant_id filter
        url = reverse("funding_feed-list") + f"?grant_id={grant.id}&page=1"
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Verify that cache was not used for this request
        # The view should not cache responses when grant_id is provided
        cache_key = "funding_feed:latest:all:all:none:1-20"
        cached_response = cache.get(cache_key)

        # Cache should be None since grant_id disables caching
        self.assertIsNone(cached_response)

    def test_grant_id_filter_invalid_grant_id(self):
        """Test grant_id filter with invalid grant ID"""
        # Use a non-existent grant ID
        url = reverse("funding_feed-list") + "?grant_id=99999"
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 0)

    def test_created_by_filter(self):
        """Test filtering funding feed by created_by parameter"""
        # Create a third user and their preregistration post
        third_user = User.objects.create_user(
            username="thirduser", password=uuid.uuid4().hex
        )
        third_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        third_post = ResearchhubPost.objects.create(
            title="Third User Preregistration",
            created_by=third_user,
            document_type=PREREGISTRATION,
            renderable_text="Post by third user",
            slug="third-user-preregistration",
            unified_document=third_doc,
            created_date=timezone.now(),
        )

        # Test filtering by first user's ID
        url = reverse("funding_feed-list") + f"?created_by={self.user.id}"
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Should only return posts created by self.user
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(
            response.data["results"][0]["content_object"]["id"], self.post.id
        )

        # Test filtering by other_user's ID
        url = reverse("funding_feed-list") + f"?created_by={self.other_user.id}"
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Should only return posts created by other_user
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(
            response.data["results"][0]["content_object"]["id"], self.other_post.id
        )

        # Test filtering by third_user's ID
        url = reverse("funding_feed-list") + f"?created_by={third_user.id}"
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Should only return posts created by third_user
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(
            response.data["results"][0]["content_object"]["id"], third_post.id
        )

    def _create_moderated_preregistration(self, created_by, status_value):
        """Create a preregistration whose document has moderation `status_value`."""
        document = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION, status=status_value
        )
        return ResearchhubPost.objects.create(
            title=f"{status_value} Preregistration",
            created_by=created_by,
            document_type=PREREGISTRATION,
            renderable_text="A preregistration under moderation",
            slug=f"{status_value.lower()}-preregistration",
            unified_document=document,
            created_date=timezone.now(),
        )

    def test_created_by_self_includes_own_pending_and_declined(self):
        """An author sees their own proposals in moderation or declined."""
        # Arrange
        pending_post = self._create_moderated_preregistration(
            self.user, ResearchhubUnifiedDocument.PENDING
        )
        declined_post = self._create_moderated_preregistration(
            self.user, ResearchhubUnifiedDocument.DECLINED
        )
        url = reverse("funding_feed-list") + f"?created_by={self.user.id}"

        # Act
        response = self.client.get(url)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        post_ids = [item["content_object"]["id"] for item in response.data["results"]]
        self.assertIn(self.post.id, post_ids)
        self.assertIn(pending_post.id, post_ids)
        self.assertIn(declined_post.id, post_ids)

    def test_created_by_other_user_excludes_their_pending(self):
        """Someone else's list still shows only proposals that cleared moderation."""
        # Arrange
        pending_post = self._create_moderated_preregistration(
            self.other_user, ResearchhubUnifiedDocument.PENDING
        )
        url = reverse("funding_feed-list") + f"?created_by={self.other_user.id}"

        # Act
        response = self.client.get(url)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        post_ids = [item["content_object"]["id"] for item in response.data["results"]]
        self.assertIn(self.other_post.id, post_ids)
        self.assertNotIn(pending_post.id, post_ids)

    def test_created_by_self_anonymous_excludes_pending(self):
        """Signed out, a user's list shows only proposals that cleared moderation."""
        # Arrange
        pending_post = self._create_moderated_preregistration(
            self.user, ResearchhubUnifiedDocument.PENDING
        )
        self.client.force_authenticate(user=None)
        url = reverse("funding_feed-list") + f"?created_by={self.user.id}"

        # Act
        response = self.client.get(url)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        post_ids = [item["content_object"]["id"] for item in response.data["results"]]
        self.assertNotIn(pending_post.id, post_ids)

    def _create_private_preregistration(self, created_by):
        """Create a private (non-public) preregistration post for `created_by`."""
        private_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION, is_public=False
        )
        return ResearchhubPost.objects.create(
            title="Private Preregistration",
            created_by=created_by,
            document_type=PREREGISTRATION,
            renderable_text="This is a private preregistration post",
            slug="private-preregistration",
            unified_document=private_doc,
            created_date=timezone.now(),
        )

    def test_created_by_includes_private_for_author(self):
        """The author sees their own private preregistration on their feed."""
        # Arrange
        private_post = self._create_private_preregistration(self.user)

        # Act
        url = reverse("funding_feed-list") + f"?created_by={self.user.id}"
        response = self.client.get(url)  # authenticated as self.user in setUp

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        post_ids = [item["content_object"]["id"] for item in response.data["results"]]
        self.assertIn(private_post.id, post_ids)

    def test_created_by_excludes_private_for_anonymous(self):
        """Anonymous viewers never see a private preregistration via created_by."""
        # Arrange
        private_post = self._create_private_preregistration(self.user)
        anonymous_client = APIClient()

        # Act
        url = reverse("funding_feed-list") + f"?created_by={self.user.id}"
        response = anonymous_client.get(url)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        post_ids = [item["content_object"]["id"] for item in response.data["results"]]
        self.assertNotIn(private_post.id, post_ids)
        self.assertIn(self.post.id, post_ids)  # public one still shows

    def test_created_by_excludes_private_for_other_user(self):
        """An unrelated authenticated user does not see another's private prereg."""
        # Arrange
        private_post = self._create_private_preregistration(self.user)
        other_client = APIClient()
        other_client.force_authenticate(user=self.other_user)

        # Act
        url = reverse("funding_feed-list") + f"?created_by={self.user.id}"
        response = other_client.get(url)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        post_ids = [item["content_object"]["id"] for item in response.data["results"]]
        self.assertNotIn(private_post.id, post_ids)

    def test_created_by_includes_private_for_moderator(self):
        """Moderators see private preregistrations so they can moderate them."""
        # Arrange
        private_post = self._create_private_preregistration(self.user)
        moderator = User.objects.create_user(
            username="moderator", password=uuid.uuid4().hex, moderator=True
        )
        moderator_client = APIClient()
        moderator_client.force_authenticate(user=moderator)

        # Act
        url = reverse("funding_feed-list") + f"?created_by={self.user.id}"
        response = moderator_client.get(url)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        post_ids = [item["content_object"]["id"] for item in response.data["results"]]
        self.assertIn(private_post.id, post_ids)

    def test_public_discovery_feed_excludes_private(self):
        """``:public`` discovery never leaks private work (anonymous / no viewer)."""
        # Arrange
        private_post = self._create_private_preregistration(self.user)
        anon_client = APIClient()

        # Act
        response = anon_client.get(reverse("funding_feed-list"))

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        post_ids = [item["content_object"]["id"] for item in response.data["results"]]
        self.assertNotIn(private_post.id, post_ids)

    @patch("feed.views.funding_feed_view.cache")
    def test_include_private_shows_private_for_moderator(self, mock_cache):
        # Arrange
        private_post = self._create_private_preregistration(self.user)
        moderator = User.objects.create_user(
            username="funding_include_private_mod",
            password=uuid.uuid4().hex,
            moderator=True,
        )
        mod_client = APIClient()
        mod_client.force_authenticate(user=moderator)

        # Act
        response = mod_client.get(
            reverse("funding_feed-list"),
            {"include_private": "true", "page": 1},
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        post_ids = [item["content_object"]["id"] for item in response.data["results"]]
        self.assertIn(private_post.id, post_ids)
        mock_cache.get.assert_not_called()
        mock_cache.set.assert_not_called()

    @patch("feed.views.funding_feed_view.cache")
    def test_include_private_shows_private_for_hub_editor(self, mock_cache):
        # Arrange
        from user.tests.helpers import create_hub_editor

        private_post = self._create_private_preregistration(self.user)
        editor = create_hub_editor(
            "funding_include_private_editor", "Funding Include Private Hub"
        )[0]
        editor_client = APIClient()
        editor_client.force_authenticate(user=editor)
        mock_cache.get.return_value = None

        # Act
        response = editor_client.get(
            reverse("funding_feed-list"),
            {"include_private": "true", "page": 1},
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        post_ids = [item["content_object"]["id"] for item in response.data["results"]]
        self.assertIn(private_post.id, post_ids)
        mock_cache.get.assert_not_called()
        mock_cache.set.assert_not_called()

    def test_include_private_ignored_for_non_mod(self):
        """Non-mods cannot force private via include_private; stay on :public."""
        # Arrange — private owned by self.user; request as unrelated other_user
        private_post = self._create_private_preregistration(self.user)
        outsider_client = APIClient()
        outsider_client.force_authenticate(user=self.other_user)

        # Act
        response = outsider_client.get(
            reverse("funding_feed-list"),
            {"include_private": "true"},
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        post_ids = [item["content_object"]["id"] for item in response.data["results"]]
        self.assertNotIn(private_post.id, post_ids)

    @patch.object(
        FundingFeedViewSet,
        "_include_private_for_privileged",
        side_effect=[False, True],
    )
    def test_list_reuses_include_private_decision_in_queryset(
        self, mock_include_private
    ):
        """list()'s auth decision must be reused so a later privilege flip
        cannot select private rows into a public cache key."""
        # Arrange — outsider has no private visibility (stays on :public)
        private_post = self._create_private_preregistration(self.user)
        outsider_client = APIClient()
        outsider_client.force_authenticate(user=self.other_user)

        # Act
        response = outsider_client.get(
            reverse("funding_feed-list"),
            {"include_private": "true", "page": 1},
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        post_ids = [item["content_object"]["id"] for item in response.data["results"]]
        self.assertNotIn(private_post.id, post_ids)
        mock_include_private.assert_called_once()

    def test_moderator_discovery_includes_private_via_admin_segment(self):
        # Arrange
        private_post = self._create_private_preregistration(self.user)
        moderator = User.objects.create_user(
            username="funding_mod_no_param",
            password=uuid.uuid4().hex,
            moderator=True,
        )
        mod_client = APIClient()
        mod_client.force_authenticate(user=moderator)

        # Act
        response = mod_client.get(reverse("funding_feed-list"))

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        post_ids = [item["content_object"]["id"] for item in response.data["results"]]
        self.assertIn(private_post.id, post_ids)

    def test_created_by_filter_disables_caching(self):
        """Test that created_by filter disables caching"""
        # Clear cache before test
        cache.clear()

        # Make request with created_by filter
        url = reverse("funding_feed-list") + f"?created_by={self.user.id}&page=1"
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Verify that cache was not used for this request
        # The view should not cache responses when created_by is provided
        cache_key = "funding_feed:latest:all:all:none:1-20"
        cached_response = cache.get(cache_key)

        # Cache should be None since created_by disables caching
        self.assertIsNone(cached_response)

    def test_created_by_filter_with_fundraise_status(self):
        """Test created_by filter combined with fundraise_status filter"""
        # Create another user with posts and fundraises
        fourth_user = User.objects.create_user(
            username="fourthuser", password=uuid.uuid4().hex
        )

        # Create an open fundraise post for fourth_user
        fourth_doc_open = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        fourth_post_open = ResearchhubPost.objects.create(
            title="Fourth User Open Fundraise",
            created_by=fourth_user,
            document_type=PREREGISTRATION,
            renderable_text="Open fundraise by fourth user",
            slug="fourth-user-open-fundraise",
            unified_document=fourth_doc_open,
            created_date=timezone.now(),
        )

        escrow_fourth_open = Escrow.objects.create(
            amount_holding=0,
            hold_type=Escrow.FUNDRAISE,
            created_by=fourth_user,
            content_type=ContentType.objects.get_for_model(ResearchhubUnifiedDocument),
            object_id=fourth_doc_open.id,
        )
        Fundraise.objects.create(
            created_by=fourth_user,
            unified_document=fourth_doc_open,
            escrow=escrow_fourth_open,
            status=Fundraise.OPEN,
            goal_amount=100,
        )

        # Create a closed fundraise post for fourth_user
        fourth_doc_closed = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        fourth_post_closed = ResearchhubPost.objects.create(
            title="Fourth User Closed Fundraise",
            created_by=fourth_user,
            document_type=PREREGISTRATION,
            renderable_text="Closed fundraise by fourth user",
            slug="fourth-user-closed-fundraise",
            unified_document=fourth_doc_closed,
            created_date=timezone.now(),
        )

        escrow_fourth_closed = Escrow.objects.create(
            amount_holding=0,
            hold_type=Escrow.FUNDRAISE,
            created_by=fourth_user,
            content_type=ContentType.objects.get_for_model(ResearchhubUnifiedDocument),
            object_id=fourth_doc_closed.id,
        )
        Fundraise.objects.create(
            created_by=fourth_user,
            unified_document=fourth_doc_closed,
            escrow=escrow_fourth_closed,
            status=Fundraise.COMPLETED,
            goal_amount=100,
        )

        # Test created_by + OPEN fundraise_status
        url = (
            reverse("funding_feed-list")
            + f"?created_by={fourth_user.id}&fundraise_status=OPEN"
        )
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Should only return OPEN fundraises created by fourth_user
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(
            response.data["results"][0]["content_object"]["id"], fourth_post_open.id
        )

        # Test created_by + CLOSED fundraise_status
        url = (
            reverse("funding_feed-list")
            + f"?created_by={fourth_user.id}&fundraise_status=CLOSED"
        )
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Should only return CLOSED fundraises created by fourth_user
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(
            response.data["results"][0]["content_object"]["id"], fourth_post_closed.id
        )

        # Test created_by filter for different user
        url = (
            reverse("funding_feed-list")
            + f"?created_by={self.user.id}&fundraise_status=OPEN"
        )
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Should only return OPEN fundraises created by self.user
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(
            response.data["results"][0]["content_object"]["id"], self.post.id
        )

    def test_include_ended_parameter(self):
        """Test include_ended parameter behavior and fundraise_status=CLOSED override"""

        # Create an expired OPEN fundraise (past end_date but status still OPEN)
        expired_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        expired_post = ResearchhubPost.objects.create(
            title="Expired Open Post",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=expired_doc,
        )

        escrow_expired = Escrow.objects.create(
            amount_holding=0,
            hold_type=Escrow.FUNDRAISE,
            created_by=self.user,
            content_type=ContentType.objects.get_for_model(ResearchhubUnifiedDocument),
            object_id=expired_doc.id,
        )

        Fundraise.objects.create(
            created_by=self.user,
            unified_document=expired_doc,
            escrow=escrow_expired,
            status=Fundraise.OPEN,
            goal_amount=100,
            end_date=timezone.now()
            - timezone.timedelta(days=10),  # Expired 10 days ago
        )

        # Test default behavior (include_ended=true)
        url = reverse("funding_feed-list")
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Should include all items: self.post (OPEN), self.other_post (COMPLETED),
        # expired_post (OPEN+Expired)
        post_ids = [item["content_object"]["id"] for item in response.data["results"]]
        self.assertIn(self.post.id, post_ids)
        self.assertIn(self.other_post.id, post_ids)
        self.assertIn(expired_post.id, post_ids)

        # Test include_ended=false (should exclude expired items)
        url = reverse("funding_feed-list") + "?include_ended=false"
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Should exclude expired_post but include self.post (OPEN+Active) and
        # self.other_post (COMPLETED)
        post_ids = [item["content_object"]["id"] for item in response.data["results"]]
        self.assertIn(self.post.id, post_ids)
        self.assertIn(self.other_post.id, post_ids)
        self.assertNotIn(expired_post.id, post_ids)

        # Create a unified document with BOTH completed and open-expired fundraises
        # This is needed to properly test the include_ended override regression
        mixed_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        mixed_post = ResearchhubPost.objects.create(
            title="Mixed Status Post",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=mixed_doc,
        )

        # Create completed fundraise (will be included by fundraise_status=CLOSED)
        completed_escrow = Escrow.objects.create(
            amount_holding=0,
            hold_type=Escrow.FUNDRAISE,
            created_by=self.user,
            content_type=ContentType.objects.get_for_model(ResearchhubUnifiedDocument),
            object_id=mixed_doc.id,
        )
        Fundraise.objects.create(
            created_by=self.user,
            unified_document=mixed_doc,
            escrow=completed_escrow,
            status=Fundraise.COMPLETED,
            goal_amount=100,
            end_date=timezone.now() - timezone.timedelta(days=5),
        )

        # Create open-expired fundraise (would be excluded by include_ended=false
        # without override)
        open_expired_escrow = Escrow.objects.create(
            amount_holding=50,
            hold_type=Escrow.FUNDRAISE,
            created_by=self.user,
            content_type=ContentType.objects.get_for_model(ResearchhubUnifiedDocument),
            object_id=mixed_doc.id,
        )
        Fundraise.objects.create(
            created_by=self.user,
            unified_document=mixed_doc,
            escrow=open_expired_escrow,
            status=Fundraise.OPEN,
            goal_amount=200,
            end_date=timezone.now() - timezone.timedelta(days=3),  # Expired 3 days ago
        )

        # Test fundraise_status=CLOSED overrides include_ended=false
        url = (
            reverse("funding_feed-list")
            + "?fundraise_status=CLOSED&include_ended=false"
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Should include the mixed_post because it has a COMPLETED fundraise
        # The include_ended override prevents filtering out the open-expired fundraise
        post_ids = [item["content_object"]["id"] for item in response.data["results"]]
        self.assertNotIn(
            self.post.id, post_ids
        )  # OPEN fundraise - filtered out by fundraise_status=CLOSED
        self.assertIn(self.other_post.id, post_ids)  # COMPLETED fundraise - included
        self.assertNotIn(
            expired_post.id, post_ids
        )  # OPEN fundraise - filtered out by fundraise_status=CLOSED
        self.assertIn(
            mixed_post.id, post_ids
        )  # Has COMPLETED fundraise - included despite open-expired one

    def test_include_ended_default_behavior(self):
        """Test that include_ended defaults to true when not specified"""
        url = reverse("funding_feed-list")
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Should return all items (default behavior)
        self.assertEqual(
            len(response.data["results"]), 2
        )  # self.post and self.other_post

    def test_upvotes_sorting(self):
        """Test sorting by upvotes (descending)"""
        # Create posts with different upvote counts
        from researchhub_document.related_models.document_filter_model import (
            DocumentFilter,
        )

        # Post with high upvotes
        high_upvotes_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        high_upvotes_filter = DocumentFilter.objects.create(upvoted_all=100)
        high_upvotes_doc.document_filter = high_upvotes_filter
        high_upvotes_doc.save()

        ResearchhubPost.objects.create(
            title="High Upvotes Post",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=high_upvotes_doc,
        )

        # Post with low upvotes
        low_upvotes_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        low_upvotes_filter = DocumentFilter.objects.create(upvoted_all=10)
        low_upvotes_doc.document_filter = low_upvotes_filter
        low_upvotes_doc.save()

        ResearchhubPost.objects.create(
            title="Low Upvotes Post",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=low_upvotes_doc,
        )

        # Test sorting by upvotes
        url = reverse("funding_feed-list")
        response = self.client.get(url, {"ordering": "upvotes"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Should be sorted by upvotes descending
        results = response.data["results"]
        self.assertGreaterEqual(len(results), 2)

        # Find our test posts in the results
        high_upvotes_found = False
        low_upvotes_found = False
        high_upvotes_index = -1
        low_upvotes_index = -1

        for i, result in enumerate(results):
            # Check both direct title and content_object title
            title = result.get("title") or result.get("content_object", {}).get(
                "title", ""
            )
            if title == "High Upvotes Post":
                high_upvotes_found = True
                high_upvotes_index = i
            elif title == "Low Upvotes Post":
                low_upvotes_found = True
                low_upvotes_index = i

        self.assertTrue(high_upvotes_found)
        self.assertTrue(low_upvotes_found)
        self.assertLess(high_upvotes_index, low_upvotes_index)

    def test_most_applicants_sorting(self):
        """Test sorting by most applicants (descending)"""
        # Create posts with different application counts
        # Post with many applications
        many_apps_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        ResearchhubPost.objects.create(
            title="Many Applications Post",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=many_apps_doc,
        )

        # Create a fundraise for this post
        many_apps_fundraise = Fundraise.objects.create(
            created_by=self.user,
            unified_document=many_apps_doc,
            goal_amount=1000,
            goal_currency=USD,
        )

        # Create multiple contributors for the fundraise
        for i in range(3):
            # Create a separate user for each contribution
            contributor = User.objects.create_user(
                username=f"contributor{i}", password=uuid.uuid4().hex
            )
            # Create a purchase/contribution to the fundraise
            Purchase.objects.create(
                user=contributor,
                item=many_apps_fundraise,
                purchase_type=Purchase.FUNDRAISE_CONTRIBUTION,
                purchase_method=Purchase.OFF_CHAIN,
                amount="100",
            )

        # Post with few applications
        few_apps_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        ResearchhubPost.objects.create(
            title="Few Applications Post",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=few_apps_doc,
        )

        # Create a fundraise for this post
        few_apps_fundraise = Fundraise.objects.create(
            created_by=self.user,
            unified_document=few_apps_doc,
            goal_amount=500,
            goal_currency=USD,
        )

        # Create one contributor for the fundraise
        contributor = User.objects.create_user(
            username="few_contributor", password=uuid.uuid4().hex
        )
        # Create a purchase/contribution to the fundraise
        Purchase.objects.create(
            user=contributor,
            item=few_apps_fundraise,
            purchase_type=Purchase.FUNDRAISE_CONTRIBUTION,
            purchase_method=Purchase.OFF_CHAIN,
            amount="50",
        )

        # Test sorting by most applicants
        url = reverse("funding_feed-list")
        response = self.client.get(url, {"ordering": "most_applicants"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Should be sorted by application count descending
        results = response.data["results"]
        self.assertGreaterEqual(len(results), 2)

        # Find our test posts in the results
        many_apps_found = False
        few_apps_found = False
        many_apps_index = -1
        few_apps_index = -1

        for i, result in enumerate(results):
            # Check both direct title and content_object title
            title = result.get("title") or result.get("content_object", {}).get(
                "title", ""
            )
            if title == "Many Applications Post":
                many_apps_found = True
                many_apps_index = i
            elif title == "Few Applications Post":
                few_apps_found = True
                few_apps_index = i

        self.assertTrue(many_apps_found)
        self.assertTrue(few_apps_found)
        self.assertLess(many_apps_index, few_apps_index)

    def test_amount_raised_sorting(self):
        """Test sorting by amount raised (descending)"""
        from reputation.models import Escrow

        # Post with high amount raised
        high_amount_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        ResearchhubPost.objects.create(
            title="High Amount Post",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=high_amount_doc,
        )

        # Create fundraise first
        high_amount_fundraise = Fundraise.objects.create(
            created_by=self.user,
            unified_document=high_amount_doc,
            goal_amount=1000,
            goal_currency=USD,
        )

        # Create escrow with high amount
        from django.contrib.contenttypes.models import ContentType

        fundraise_content_type = ContentType.objects.get_for_model(Fundraise)

        high_amount_escrow = Escrow.objects.create(
            created_by=self.user,
            hold_type=Escrow.FUNDRAISE,
            amount_holding=500,
            amount_paid=300,
            content_type=fundraise_content_type,
            object_id=high_amount_fundraise.id,
        )

        # Link escrow to fundraise
        high_amount_fundraise.escrow = high_amount_escrow
        high_amount_fundraise.save()

        # Post with low amount raised
        low_amount_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        ResearchhubPost.objects.create(
            title="Low Amount Post",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=low_amount_doc,
        )

        # Create fundraise first
        low_amount_fundraise = Fundraise.objects.create(
            created_by=self.user,
            unified_document=low_amount_doc,
            goal_amount=500,
            goal_currency=USD,
        )

        # Create escrow with low amount
        low_amount_escrow = Escrow.objects.create(
            created_by=self.user,
            hold_type=Escrow.FUNDRAISE,
            amount_holding=100,
            amount_paid=50,
            content_type=fundraise_content_type,
            object_id=low_amount_fundraise.id,
        )

        # Link escrow to fundraise
        low_amount_fundraise.escrow = low_amount_escrow
        low_amount_fundraise.save()

        # Test sorting by amount raised
        url = reverse("funding_feed-list")
        response = self.client.get(url, {"ordering": "amount_raised"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Should be sorted by amount raised descending
        results = response.data["results"]
        self.assertGreaterEqual(len(results), 2)

        # Find our test posts in the results
        high_amount_found = False
        low_amount_found = False
        high_amount_index = -1
        low_amount_index = -1

        for i, result in enumerate(results):
            # Check both direct title and content_object title
            title = result.get("title") or result.get("content_object", {}).get(
                "title", ""
            )
            if title == "High Amount Post":
                high_amount_found = True
                high_amount_index = i
            elif title == "Low Amount Post":
                low_amount_found = True
                low_amount_index = i

        self.assertTrue(high_amount_found)
        self.assertTrue(low_amount_found)
        self.assertLess(high_amount_index, low_amount_index)

    def test_ordering_validation(self):
        """
        Test that FundOrderingFilter handles different ordering scenarios correctly.
        """
        from unittest.mock import Mock, patch

        from feed.filters import FundOrderingFilter

        filter_instance = FundOrderingFilter()
        factory = APIRequestFactory()
        mock_queryset = Mock()
        mock_view = Mock()

        # Setup view with ordering_fields
        mock_view.ordering_fields = [
            "best",
            "upvotes",
            "most_applicants",
            "amount_raised",
        ]
        mock_view.ordering = "best"
        mock_view.is_grant_view = False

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

        # Test best sorting (default - no ordering param for funding feeds)
        request = factory.get("/")
        drf_request = Request(request)
        with (
            patch.object(filter_instance, "_apply_best_sorting") as mock_best,
            patch.object(filter_instance, "_apply_include_ended_filter") as mock_filter,
        ):
            mock_filter.return_value = mock_queryset
            mock_best.return_value = mock_queryset
            filter_instance.filter_queryset(drf_request, mock_queryset, mock_view)
            # Check that it was called with queryset and model_config
            self.assertEqual(mock_best.call_count, 1)
            args = mock_best.call_args[0]
            self.assertEqual(args[0], mock_queryset)
            self.assertIn("model_class", args[1])  # model_config has model_class

        # Test best sorting (explicit best)
        request = factory.get("/?ordering=best")
        drf_request = Request(request)
        with (
            patch.object(filter_instance, "_apply_best_sorting") as mock_best,
            patch.object(filter_instance, "_apply_include_ended_filter") as mock_filter,
        ):
            mock_filter.return_value = mock_queryset
            mock_best.return_value = mock_queryset
            filter_instance.filter_queryset(drf_request, mock_queryset, mock_view)
            # Check that it was called with queryset and model_config
            self.assertEqual(mock_best.call_count, 1)
            args = mock_best.call_args[0]
            self.assertEqual(args[0], mock_queryset)
            self.assertIn("model_class", args[1])  # model_config has model_class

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

        # Test comma-separated values - should take first field
        request = factory.get("/?ordering=upvotes,created_date")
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

        # Test whitespace handling
        request = factory.get("/?ordering= upvotes ")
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
        """Test ordering validation through the actual API endpoint."""
        # Test valid ordering
        response = self.client.get(
            reverse("funding_feed-list"), {"ordering": "upvotes"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Test invalid ordering - should fall back to default (best)
        response = self.client.get(
            reverse("funding_feed-list"), {"ordering": "invalid_field"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Test with '-' prefix - should work
        response = self.client.get(
            reverse("funding_feed-list"), {"ordering": "-upvotes"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Test multiple fields - should take first valid one
        response = self.client.get(
            reverse("funding_feed-list"), {"ordering": "invalid_field,upvotes"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def _create_fundraise_post(self, title, amount, status, created_date=None):
        """Helper to create a fundraise post for testing"""
        doc = ResearchhubUnifiedDocument.objects.create(document_type=PREREGISTRATION)
        post = ResearchhubPost.objects.create(
            title=title,
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=doc,
        )
        if created_date:
            ResearchhubPost.objects.filter(id=post.id).update(created_date=created_date)
            post.refresh_from_db()

        escrow = Escrow.objects.create(
            amount_holding=amount,
            amount_paid=0,
            hold_type=Escrow.FUNDRAISE,
            created_by=self.user,
            content_type=ContentType.objects.get_for_model(ResearchhubUnifiedDocument),
            object_id=doc.id,
        )
        Fundraise.objects.create(
            created_by=self.user,
            unified_document=doc,
            escrow=escrow,
            status=status,
            goal_amount=amount * 2,
            goal_currency=USD,
        )
        return post.id

    def test_best_sorting_orders_by_open_and_amount_first(self):
        """Test best sorting: open items sorted by amount descending"""
        high = self._create_fundraise_post("High", 1000, Fundraise.OPEN)
        low = self._create_fundraise_post("Low", 100, Fundraise.OPEN)

        response = self.client.get(reverse("funding_feed-list"), {"ordering": "best"})
        result_ids = [r["content_object"]["id"] for r in response.data["results"]]

        self.assertLess(result_ids.index(high), result_ids.index(low))

    def test_best_sorting_sinks_old_money_and_spotlights_new(self):
        """Test best sorting: old money loses weight, new posts get a spotlight"""
        # Arrange: at 3 USD/RSC. Old: $3,000 raised in a fundraise that started
        # 200 days ago and was extended (90-day money half-life): 2.2. Recent:
        # $600 in a 30-day fundraise 10 days in (15-day half-life): 3.7. New:
        # nothing raised, but the +8 launch spotlight.
        now = timezone.now()
        old_big = self._create_fundraise_post(
            "Old big", 1000, Fundraise.OPEN, now - timezone.timedelta(days=200)
        )
        Fundraise.objects.filter(unified_document__posts__id=old_big).update(
            start_date=now - timezone.timedelta(days=200),
            end_date=now + timezone.timedelta(days=20),
        )
        recent_small = self._create_fundraise_post(
            "Recent small", 200, Fundraise.OPEN, now - timezone.timedelta(days=10)
        )
        Fundraise.objects.filter(unified_document__posts__id=recent_small).update(
            start_date=now - timezone.timedelta(days=10),
            end_date=now + timezone.timedelta(days=20),
        )
        new_unfunded = self._create_fundraise_post("New", 0, Fundraise.OPEN)

        # Act
        response = self.client.get(reverse("funding_feed-list"), {"ordering": "best"})

        # Assert
        result_ids = [r["content_object"]["id"] for r in response.data["results"]]
        self.assertLess(result_ids.index(new_unfunded), result_ids.index(recent_small))
        self.assertLess(result_ids.index(recent_small), result_ids.index(old_big))

    def test_best_sorting_puts_expired_open_fundraise_after_live_ones(self):
        """Test best sorting: OPEN past its end date ranks with the closed ones"""
        # Arrange
        expired = self._create_fundraise_post("Expired", 1000, Fundraise.OPEN)
        Fundraise.objects.filter(unified_document__posts__id=expired).update(
            end_date=timezone.now() - timezone.timedelta(days=1)
        )
        live = self._create_fundraise_post("Live", 10, Fundraise.OPEN)

        # Act
        response = self.client.get(reverse("funding_feed-list"), {"ordering": "best"})

        # Assert
        results = response.data["results"]
        result_ids = [r["content_object"]["id"] for r in results]
        self.assertLess(result_ids.index(live), result_ids.index(expired))

    def test_best_sorting_orders_closed_by_end_date(self):
        """Test best sorting: closed items sorted by when they ended, not amount"""
        # Arrange
        now = timezone.now()
        older_large = self._create_fundraise_post(
            "Older large", 1000, Fundraise.COMPLETED, now - timezone.timedelta(days=5)
        )
        recent_small = self._create_fundraise_post(
            "Recent small", 100, Fundraise.COMPLETED, now - timezone.timedelta(days=10)
        )
        Fundraise.objects.filter(unified_document__posts__id=older_large).update(
            end_date=now - timezone.timedelta(days=4),
            updated_date=now - timezone.timedelta(days=3),
        )
        # Completed early yesterday; planned end date still in the future
        Fundraise.objects.filter(unified_document__posts__id=recent_small).update(
            end_date=now + timezone.timedelta(days=20),
            updated_date=now - timezone.timedelta(days=1),
        )

        # Act
        response = self.client.get(reverse("funding_feed-list"), {"ordering": "best"})

        # Assert
        result_ids = [r["content_object"]["id"] for r in response.data["results"]]
        self.assertLess(result_ids.index(recent_small), result_ids.index(older_large))

    def test_best_sorting_orders_shows_closed_after_open(self):
        """Test best sorting: all open items appear before closed items"""
        open_item = self._create_fundraise_post("Open", 100, Fundraise.OPEN)
        closed_item = self._create_fundraise_post("Closed", 1000, Fundraise.COMPLETED)

        response = self.client.get(reverse("funding_feed-list"), {"ordering": "best"})
        result_ids = [r["content_object"]["id"] for r in response.data["results"]]

        self.assertLess(result_ids.index(open_item), result_ids.index(closed_item))

    def test_best_sorting_counts_all_fundraises_raised(self):
        """
        Test best sorting: amount raised includes closed fundraises on the same doc
        """
        # Post with $10k closed + $50 open
        doc = ResearchhubUnifiedDocument.objects.create(document_type=PREREGISTRATION)
        post_historical = ResearchhubPost.objects.create(
            title="Historical",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=doc,
        )
        ct = ContentType.objects.get_for_model(ResearchhubUnifiedDocument)

        # Closed fundraise $10k
        Fundraise.objects.create(
            created_by=self.user,
            unified_document=doc,
            status=Fundraise.COMPLETED,
            escrow=Escrow.objects.create(
                amount_holding=0,
                amount_paid=10000,
                hold_type=Escrow.FUNDRAISE,
                created_by=self.user,
                content_type=ct,
                object_id=doc.id,
            ),
        )
        # Open fundraise $50
        Fundraise.objects.create(
            created_by=self.user,
            unified_document=doc,
            status=Fundraise.OPEN,
            escrow=Escrow.objects.create(
                amount_holding=50,
                amount_paid=0,
                hold_type=Escrow.FUNDRAISE,
                created_by=self.user,
                content_type=ct,
                object_id=doc.id,
            ),
        )

        # Post with $500 open only
        post_current = self._create_fundraise_post("Current", 500, Fundraise.OPEN)

        response = self.client.get(reverse("funding_feed-list"), {"ordering": "best"})
        result_ids = [r["content_object"]["id"] for r in response.data["results"]]

        # $10k closed + $50 open outranks $500 open: both are open, all RSC counts
        self.assertLess(
            result_ids.index(post_historical.id), result_ids.index(post_current)
        )

    def test_upvotes_sorting_fallback_to_score_when_no_document_filter(self):
        """
        Test upvotes sorting falls back to post.score when document_filter is NULL.
        """
        # Arrange
        doc_high = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        post_high_score = ResearchhubPost.objects.create(
            title="High Score Post",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=doc_high,
            score=100,
        )

        doc_medium = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        post_medium_score = ResearchhubPost.objects.create(
            title="Medium Score Post",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=doc_medium,
            score=50,
        )

        doc_low = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        post_low_score = ResearchhubPost.objects.create(
            title="Low Score Post",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=doc_low,
            score=10,
        )

        # Remove document_filter references to test fallback behavior
        ResearchhubUnifiedDocument.objects.filter(
            id__in=[doc_high.id, doc_medium.id, doc_low.id]
        ).update(document_filter=None)
        doc_high.refresh_from_db()
        doc_medium.refresh_from_db()
        doc_low.refresh_from_db()

        # Act
        response = self.client.get(
            reverse("funding_feed-list"), {"ordering": "upvotes"}
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertIsNone(doc_high.document_filter_id)
        self.assertIsNone(doc_medium.document_filter_id)
        self.assertIsNone(doc_low.document_filter_id)

        result_ids = [r["content_object"]["id"] for r in response.data["results"]]

        high_idx = result_ids.index(post_high_score.id)
        medium_idx = result_ids.index(post_medium_score.id)
        low_idx = result_ids.index(post_low_score.id)

        self.assertLess(
            high_idx,
            medium_idx,
            "Post with score=100 should appear before post with score=50",
        )
        self.assertLess(
            medium_idx,
            low_idx,
            "Post with score=50 should appear before post with score=10",
        )

    def test_best_sorting_with_grant_id_orders_by_amount_raised(self):
        """Test that 'best' with grant_id ranks open proposals by amount raised."""
        # Arrange
        grant = Grant.objects.create(
            created_by=self.user,
            unified_document=ResearchhubUnifiedDocument.objects.create(
                document_type=GRANT
            ),
            amount=10000,
            currency=USD,
        )

        posts_with_amounts = []
        for amount in [500, 5000, 1000]:  # Intentionally not sorted
            doc = ResearchhubUnifiedDocument.objects.create(
                document_type=PREREGISTRATION
            )
            post = ResearchhubPost.objects.create(
                title=f"Proposal {amount}",
                created_by=self.user,
                document_type=PREREGISTRATION,
                unified_document=doc,
            )
            GrantApplication.objects.create(
                grant=grant, preregistration_post=post, applicant=self.user
            )
            escrow = Escrow.objects.create(
                created_by=self.user,
                amount_holding=amount,
                hold_type=Escrow.FUNDRAISE,
                content_type=ContentType.objects.get_for_model(
                    ResearchhubUnifiedDocument
                ),
                object_id=doc.id,
            )
            Fundraise.objects.create(
                created_by=self.user,
                unified_document=doc,
                escrow=escrow,
                goal_amount=10000,
                status=Fundraise.OPEN,
            )
            posts_with_amounts.append((post.id, amount))

        # Act
        response = self.client.get(
            reverse("funding_feed-list"),
            {"grant_id": grant.id, "ordering": "best"},
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        result_ids = [r["content_object"]["id"] for r in response.data["results"]]

        # Should be sorted by amount raised: 5000 > 1000 > 500
        sorted_by_amount = sorted(posts_with_amounts, key=lambda x: x[1], reverse=True)
        expected_order = [p[0] for p in sorted_by_amount]

        for i, post_id in enumerate(expected_order):
            self.assertEqual(
                result_ids[i],
                post_id,
                f"Position {i} should be post with amount {sorted_by_amount[i][1]}",
            )

    def test_funded_by_filter_returns_proposals_applied_to_users_grants(self):
        """Test funded_by filter returns proposals that applied to the user's grants."""
        # Arrange
        grant_creator = User.objects.create_user(
            username="grant_creator", password=uuid.uuid4().hex
        )

        grant_doc = ResearchhubUnifiedDocument.objects.create(document_type=GRANT)
        ResearchhubPost.objects.create(
            title="Grant Post",
            created_by=grant_creator,
            document_type=GRANT,
            unified_document=grant_doc,
        )
        test_grant = Grant.objects.create(
            created_by=grant_creator,
            unified_document=grant_doc,
            amount=10000,
            currency=USD,
            status=Grant.OPEN,
        )

        GrantApplication.objects.create(
            grant=test_grant,
            preregistration_post=self.post,
            applicant=self.user,
        )

        # Act
        response = self.client.get(
            reverse("funding_feed-list") + f"?funded_by={grant_creator.id}"
        )

        # Assert
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(
            response.data["results"][0]["content_object"]["id"], self.post.id
        )

    def test_funded_by_filter_returns_empty_for_user_with_no_grants(self):
        """
        Test funded_by filter returns empty when user has no grants with applications.
        """
        # Arrange
        user_without_grants = User.objects.create_user(
            username="no_grants", password=uuid.uuid4().hex
        )

        # Act
        response = self.client.get(
            reverse("funding_feed-list") + f"?funded_by={user_without_grants.id}"
        )

        # Assert
        self.assertEqual(len(response.data["results"]), 0)


class FundingFeedPageCostTests(AWSMockTestCase):
    """A page the shared cache does not hold is serialized on every request, so
    its cost must not grow with the number of cards on it."""

    UNCACHED_CLOSED_PAGE = {
        "content_type": "PREREGISTRATION",
        "fundraise_status": "CLOSED",
        "ordering": "newest",
    }

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        RscExchangeRate.objects.create(
            price_source=COIN_GECKO, rate=0.5, real_rate=0.5, target_currency=USD
        )
        cls.funder = cls._user("funder")
        cls.reviewer = cls._user("reviewer")
        cls.contributors = [cls._user(f"contributor{i}") for i in range(3)]
        grant_document = ResearchhubUnifiedDocument.objects.create(document_type=GRANT)
        ResearchhubPost.objects.create(
            title="RFP",
            created_by=cls.funder,
            document_type=GRANT,
            unified_document=grant_document,
            slug="rfp",
        )
        cls.grant = Grant.objects.create(
            created_by=cls.funder,
            unified_document=grant_document,
            amount=1000,
            currency=USD,
            organization="Org",
            description="RFP",
            status=Grant.OPEN,
        )

    @staticmethod
    def _user(username):
        return User.objects.create_user(username=username, password=uuid.uuid4().hex)

    def _closed_proposal(self, index, replies=1, reviews=1):
        """A funded proposal with everything a card shows: an author, RSC and
        USD contributors, reviews, replies, and an RFP it applied to."""
        author = self._user(f"author{index}")
        document = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION
        )
        post = ResearchhubPost.objects.create(
            title=f"Proposal {index}",
            created_by=author,
            document_type=PREREGISTRATION,
            renderable_text="Proposal",
            slug=f"proposal-{index}",
            unified_document=document,
        )
        post.authors.add(author.author_profile)
        escrow = Escrow.objects.create(
            amount_holding=0,
            amount_paid=100,
            hold_type=Escrow.FUNDRAISE,
            created_by=author,
            content_type=ContentType.objects.get_for_model(ResearchhubUnifiedDocument),
            object_id=document.id,
        )
        fundraise = Fundraise.objects.create(
            created_by=author,
            unified_document=document,
            escrow=escrow,
            status=Fundraise.COMPLETED,
            goal_amount=100,
        )
        for contributor in self.contributors[:2]:
            Purchase.objects.create(
                user=contributor,
                item=fundraise,
                purchase_type=Purchase.FUNDRAISE_CONTRIBUTION,
                purchase_method=Purchase.OFF_CHAIN,
                amount="10",
            )
        UsdFundraiseContribution.objects.create(
            user=self.contributors[2],
            fundraise=fundraise,
            amount_cents=1000,
            fee_cents=90,
            origin_fund_id="fund",
            destination_org_id="org",
        )
        for _ in range(replies):
            self._comment(post, author, GENERIC_COMMENT)
        for score in range(reviews):
            Review.objects.create(
                created_by=self.reviewer,
                content_type=ContentType.objects.get_for_model(RhCommentModel),
                object_id=self._comment(post, self.reviewer, PEER_REVIEW).id,
                unified_document=document,
                score=score + 5,
                is_assessed=True,
            )
        GrantApplication.objects.create(
            grant=self.grant, preregistration_post=post, applicant=author
        )
        return post

    @staticmethod
    def _comment(post, user, comment_type):
        thread = RhCommentThreadModel.objects.create(
            created_by=user,
            content_type=ContentType.objects.get_for_model(ResearchhubPost),
            object_id=post.id,
            thread_type=comment_type,
        )
        return RhCommentModel.objects.create(
            created_by=user,
            thread=thread,
            comment_type=comment_type,
            comment_content_json={"ops": [{"insert": "Comment."}]},
            comment_content_type=QUILL_EDITOR,
        )

    def _get_uncached_page(self, page_size):
        cache.clear()
        with CaptureQueriesContext(connection) as queries:
            response = APIClient().get(
                reverse("funding_feed-list"),
                {**self.UNCACHED_CLOSED_PAGE, "page_size": page_size},
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response, len(queries.captured_queries)

    def test_uncached_page_queries_do_not_grow_with_page_size(self):
        # Arrange
        for index in range(5):
            self._closed_proposal(index)
        self._get_uncached_page(1)  # warm per-process caches (content types)

        # Act
        one_card, one_card_queries = self._get_uncached_page(1)
        five_cards, five_card_queries = self._get_uncached_page(5)

        # Assert
        self.assertEqual(len(one_card.data["results"]), 1)
        self.assertEqual(len(five_cards.data["results"]), 5)
        self.assertEqual(five_card_queries, one_card_queries)

    def test_metrics_are_each_cards_own(self):
        # Arrange
        quiet = self._closed_proposal(0, replies=0, reviews=0)
        busy = self._closed_proposal(1, replies=3, reviews=2)

        # Act
        response, _ = self._get_uncached_page(20)

        # Assert
        metrics = {
            entry["content_object"]["id"]: entry["metrics"]
            for entry in response.data["results"]
        }
        self.assertEqual(metrics[quiet.id]["replies"], 0)
        self.assertEqual(metrics[quiet.id]["review_metrics"], {"avg": 0, "count": 0})
        self.assertEqual(metrics[busy.id]["replies"], 3)
        self.assertEqual(metrics[busy.id]["review_metrics"], {"avg": 5.5, "count": 2})

    def test_contributors_and_fundraiser_ship_with_their_profiles(self):
        # Arrange
        post = self._closed_proposal(0)

        # Act
        response, _ = self._get_uncached_page(20)

        # Assert
        fundraise = response.data["results"][0]["content_object"]["fundraise"]
        self.assertEqual(fundraise["created_by"]["id"], post.created_by_id)
        self.assertEqual(
            fundraise["created_by"]["author_profile"]["id"],
            post.created_by.author_profile.id,
        )
        self.assertEqual(fundraise["contributors"]["total"], 3)
        self.assertEqual(
            {contributor["id"] for contributor in fundraise["contributors"]["top"]},
            {contributor.id for contributor in self.contributors},
        )
        for contributor in fundraise["contributors"]["top"]:
            self.assertEqual(
                set(contributor), {"id", "author_profile", "first_name", "last_name"}
            )
            self.assertFalse(contributor["author_profile"]["is_verified"])

    def test_page_size_is_capped(self):
        # Arrange
        request = Request(
            APIRequestFactory().get("/api/funding_feed/", {"page_size": 1000})
        )

        # Act
        page_size = FundingFeedViewSet.pagination_class().get_page_size(request)

        # Assert
        self.assertEqual(page_size, 100)
