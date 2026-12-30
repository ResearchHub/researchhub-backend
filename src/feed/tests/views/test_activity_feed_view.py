from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response
from rest_framework.test import APIClient, APITestCase

from discussion.models import Vote
from feed.models import FeedEntry
from feed.serializers import (
    ACTIVITY_PARENT_COMMENT_FIELDS,
    RelatedWorkSerializer,
    serialize_feed_item,
)
from organizations.models import NonprofitFundraiseLink, NonprofitOrg
from paper.models import Paper
from purchase.models import FundingPool, Fundraise
from purchase.related_models.constants.currency import USD
from purchase.related_models.constants.rsc_exchange_currency import COIN_GECKO
from purchase.related_models.grant_application_model import GrantApplication
from purchase.related_models.grant_model import Grant
from purchase.related_models.purchase_model import Purchase
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from purchase.related_models.usd_fundraise_contribution_model import (
    UsdFundraiseContribution,
)
from researchhub_comment.constants.rh_comment_thread_types import (
    AUTHOR_UPDATE,
    COMMUNITY_REVIEW,
    GENERIC_COMMENT,
    PEER_REVIEW,
)
from researchhub_comment.related_models.rh_comment_model import RhCommentModel
from researchhub_comment.related_models.rh_comment_thread_model import (
    RhCommentThreadModel,
)
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PAPER,
    PREREGISTRATION,
    REGISTERED_REPORT,
)
from researchhub_document.related_models.researchhub_post_model import ResearchhubPost
from researchhub_document.related_models.researchhub_unified_document_model import (
    ResearchhubUnifiedDocument,
)
from review.models.review_model import Review
from user.related_models.funding_activity_model import FundingActivity
from user.related_models.user_model import AI_EXPERT_EMAIL
from user.tests.helpers import create_random_authenticated_user
from utils.test_helpers import AWSMockTestCase, create_test_user

User = get_user_model()
ACTIVITY_LIST_URL = reverse("activity_feed-list")
USER_ACTIVITY_URL = reverse("activity_feed-user-activity")
AUTHOR_ACTIVITY_URL = reverse("activity_feed-author-activity")


def _make_feed_entry(
    content_type_model,
    object_id,
    unified_document,
    user=None,
    action_date=None,
):
    ct = ContentType.objects.get_for_model(content_type_model)
    return FeedEntry.objects.create(
        content_type=ct,
        object_id=object_id,
        unified_document=unified_document,
        user=user,
        action="PUBLISH",
        action_date=action_date or timezone.now(),
        content={},
        metrics={},
    )


def _create_post_and_entry(
    user: User,
    document_type: str,
    title: str,
    **document_kwargs: object,
) -> tuple[ResearchhubUnifiedDocument, ResearchhubPost, FeedEntry]:
    """Create a post, its unified document, and a matching feed entry."""
    document = ResearchhubUnifiedDocument.objects.create(
        document_type=document_type, **document_kwargs
    )
    post = ResearchhubPost.objects.create(
        title=title,
        created_by=user,
        document_type=document_type,
        unified_document=document,
    )
    entry = _make_feed_entry(ResearchhubPost, post.id, document, user=user)
    return document, post, entry


def _create_grant(
    user: User,
    document: ResearchhubUnifiedDocument,
    status: str = Grant.OPEN,
) -> Grant:
    """Create a grant on the given unified document."""
    return Grant.objects.create(
        created_by=user,
        unified_document=document,
        amount=1000,
        currency="USD",
        status=status,
    )


class ActivityFeedBaseTests(AWSMockTestCase):
    """Shared setUp for activity feed tests."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.user = create_test_user("activity_user")
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

        self.prereg_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION,
        )
        self.prereg_post = ResearchhubPost.objects.create(
            title="Prereg Post",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=self.prereg_doc,
        )

        self.grant_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=GRANT,
        )
        self.grant_post = ResearchhubPost.objects.create(
            title="Grant Post",
            created_by=self.user,
            document_type=GRANT,
            unified_document=self.grant_doc,
        )

        self.discussion_doc = ResearchhubUnifiedDocument.objects.create(
            document_type="DISCUSSION",
        )
        self.discussion_post = ResearchhubPost.objects.create(
            title="Discussion Post",
            created_by=self.user,
            document_type="DISCUSSION",
            unified_document=self.discussion_doc,
        )

        self.prereg_entry = _make_feed_entry(
            ResearchhubPost,
            self.prereg_post.id,
            self.prereg_doc,
            user=self.user,
        )
        self.grant_entry = _make_feed_entry(
            ResearchhubPost,
            self.grant_post.id,
            self.grant_doc,
            user=self.user,
        )
        self.discussion_entry = _make_feed_entry(
            ResearchhubPost,
            self.discussion_post.id,
            self.discussion_doc,
            user=self.user,
        )


class ActivityFeedRelatedWorkTests(ActivityFeedBaseTests):
    """Test related_work field on activity feed responses."""

    def setUp(self):
        super().setUp()

        RscExchangeRate.objects.create(
            price_source=COIN_GECKO,
            rate=3.0,
            real_rate=3.0,
            target_currency=USD,
        )

        self.grant = Grant.objects.create(
            created_by=self.user,
            unified_document=self.grant_doc,
            amount=10000,
            currency="USD",
            status=Grant.OPEN,
            organization="Test Org",
        )
        self.funding_pool = FundingPool.objects.create(
            grant=self.grant,
            created_by=self.user,
            amount_holding=Decimal("100.00"),
            amount_distributed=Decimal("25.00"),
            status=FundingPool.OPEN,
        )
        self.fundraise = Fundraise.objects.create(
            unified_document=self.prereg_doc,
            created_by=self.user,
            goal_amount=Decimal("5000.00"),
            goal_currency="USD",
            status=Fundraise.OPEN,
        )

        self.grant_comment_entry = _make_feed_entry(
            RhCommentModel,
            object_id=10001,
            unified_document=self.grant_doc,
            user=self.user,
        )
        self.prereg_comment_entry = _make_feed_entry(
            RhCommentModel,
            object_id=10002,
            unified_document=self.prereg_doc,
            user=self.user,
        )

    def _get_entry(self, entry_id):
        resp = self.client.get(ACTIVITY_LIST_URL)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        entry = next(
            (entry for entry in resp.data["results"] if entry["id"] == entry_id), None
        )
        self.assertIsNotNone(entry, f"Feed entry {entry_id} not found in response")
        return entry

    def _count_feed_queries(self):
        cache.clear()
        with CaptureQueriesContext(connection) as queries:
            resp = self.client.get(ACTIVITY_LIST_URL)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        return len(queries)

    def test_related_work_on_grant_comment(self):
        # Act
        entry = self._get_entry(self.grant_comment_entry.id)

        # Assert
        related_work = entry["related_work"]
        self.assertIsNotNone(related_work)
        self.assertEqual(related_work["document_type"], "GRANT")
        self.assertEqual(related_work["title"], "Grant Post")
        self.assertEqual(related_work["unified_document_id"], self.grant_doc.id)
        self.assertIn("grant", related_work)
        self.assertEqual(related_work["grant"]["status"], Grant.OPEN)
        self.assertEqual(related_work["grant"]["organization"], "Test Org")
        self.assertIn("amount", related_work["grant"])
        self.assertEqual(related_work["grant"]["amount"]["usd"], 10000.0)
        self.assertIn("application_count", related_work["grant"])
        self.assertIn("funding_pool", related_work["grant"])
        funding_pool = related_work["grant"]["funding_pool"]
        self.assertEqual(funding_pool["id"], self.funding_pool.id)
        self.assertEqual(funding_pool["status"], FundingPool.OPEN)
        self.assertEqual(float(funding_pool["amount_holding"]["rsc"]), 100.0)
        self.assertEqual(float(funding_pool["amount_distributed"]["rsc"]), 25.0)
        self.assertEqual(float(funding_pool["amount_raised"]["rsc"]), 125.0)
        self.assertEqual(funding_pool["amount_holding"]["usd"], 300.0)

    def test_related_work_on_prereg_comment(self):
        # Act
        entry = self._get_entry(self.prereg_comment_entry.id)

        # Assert
        related_work = entry["related_work"]
        self.assertIsNotNone(related_work)
        self.assertEqual(related_work["document_type"], "PREREGISTRATION")
        self.assertEqual(related_work["title"], "Prereg Post")
        self.assertIn("fundraise", related_work)
        self.assertEqual(related_work["fundraise"]["id"], self.fundraise.id)
        self.assertEqual(related_work["fundraise"]["status"], Fundraise.OPEN)
        self.assertIn("goal_amount", related_work["fundraise"])
        self.assertIn("amount_raised", related_work["fundraise"])
        self.assertIn("start_date", related_work["fundraise"])
        self.assertIn("end_date", related_work["fundraise"])

    def test_prereg_related_work_includes_award_funding_mechanism(self):
        """A proposal applied to an award RFP exposes that mechanism."""
        # Arrange
        entry = self._proposal_entry_for_grant(Grant.AWARD, "award-feed")

        # Act
        related_work = self._get_entry(entry.id)["related_work"]

        # Assert
        self.assertEqual(related_work["funding_mechanism"], Grant.AWARD)
        self.assertNotIn("grant", related_work)

    def test_prereg_related_work_includes_funding_mechanism(self):
        """A proposal applied to a funding RFP exposes that mechanism."""
        # Arrange
        entry = self._proposal_entry_for_grant(Grant.FUNDING, "funding-feed")

        # Act
        related_work = self._get_entry(entry.id)["related_work"]

        # Assert
        self.assertEqual(related_work["funding_mechanism"], Grant.FUNDING)

    def test_prereg_related_work_omits_funding_mechanism_without_application(self):
        """A proposal with no grant application leaves the mechanism off."""
        # Act
        related_work = self._get_entry(self.prereg_comment_entry.id)["related_work"]

        # Assert
        self.assertNotIn("funding_mechanism", related_work)

    def _proposal_entry_for_grant(self, mechanism, suffix):
        grant_doc = ResearchhubUnifiedDocument.objects.create(document_type=GRANT)
        ResearchhubPost.objects.create(
            title=f"RFP {suffix}",
            created_by=self.user,
            document_type=GRANT,
            unified_document=grant_doc,
        )
        grant = Grant.objects.create(
            created_by=self.user,
            unified_document=grant_doc,
            amount=1000,
            currency="USD",
            status=Grant.OPEN,
            organization=f"Org {suffix}",
            funding_mechanism=mechanism,
        )
        prereg_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION,
        )
        prereg_post = ResearchhubPost.objects.create(
            title=f"Proposal {suffix}",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=prereg_doc,
        )
        GrantApplication.objects.create(
            grant=grant,
            preregistration_post=prereg_post,
            applicant=self.user,
        )
        return _make_feed_entry(
            RhCommentModel,
            object_id=20000 + grant.id,
            unified_document=prereg_doc,
            user=self.user,
        )

    def test_related_work_includes_document_metrics(self):
        # Arrange
        self.prereg_post.score = 12
        self.prereg_post.save(update_fields=["score"])

        # Act
        entry = self._get_entry(self.prereg_comment_entry.id)

        # Assert
        related_metrics = entry["related_work"]["metrics"]
        self.assertEqual(related_metrics["votes"], 12)
        self.assertEqual(related_metrics["adjusted_score"], 12)
        # Entry metrics mirror related-work for the activity card vote UI.
        self.assertEqual(entry["metrics"]["votes"], 12)
        self.assertEqual(entry["metrics"]["adjusted_score"], 12)

    def test_user_vote_attached_to_related_work_not_comment(self):
        # Arrange — vote is on the prereg post (card target), not the comment.
        Vote.objects.create(
            created_by=self.user,
            content_type=ContentType.objects.get_for_model(ResearchhubPost),
            object_id=self.prereg_post.id,
            vote_type=Vote.UPVOTE,
        )

        # Act
        entry = self._get_entry(self.prereg_comment_entry.id)

        # Assert
        self.assertEqual(entry["related_work"]["id"], self.prereg_post.id)
        self.assertEqual(entry["related_work"]["user_vote"]["vote_type"], Vote.UPVOTE)
        self.assertEqual(entry["user_vote"]["vote_type"], Vote.UPVOTE)

    def test_related_work_on_grant_post(self):
        # Act
        entry = self._get_entry(self.grant_entry.id)

        # Assert
        related_work = entry["related_work"]
        self.assertIsNotNone(related_work)
        self.assertEqual(related_work["document_type"], "GRANT")
        self.assertEqual(related_work["title"], "Grant Post")
        self.assertEqual(related_work["id"], self.grant_post.id)
        self.assertIn("grant", related_work)

    def test_preregistration_activity_includes_receiving_nonprofit(self):
        # Arrange
        nonprofit = NonprofitOrg.objects.create(
            name="Research Foundation",
            ein="12-3456789",
            endaoment_org_id="endaoment-123",
            base_wallet_address="0x123",
        )
        NonprofitFundraiseLink.objects.create(
            fundraise=self.fundraise,
            nonprofit=nonprofit,
        )

        # Act
        publish_entry = self._get_entry(self.prereg_entry.id)
        comment_entry = self._get_entry(self.prereg_comment_entry.id)

        # Assert
        expected = {
            "id": nonprofit.id,
            "name": nonprofit.name,
            "ein": nonprofit.ein,
            "endaoment_org_id": nonprofit.endaoment_org_id,
            "base_wallet_address": nonprofit.base_wallet_address,
        }
        self.assertEqual(publish_entry["nonprofit"], expected)
        self.assertEqual(comment_entry["nonprofit"], expected)

    def test_activity_without_receiving_nonprofit_returns_null(self):
        # Act
        entry = self._get_entry(self.grant_entry.id)

        # Assert
        self.assertIsNone(entry["nonprofit"])

    def test_related_work_includes_post_authors(self):
        # Arrange
        self.grant_post.authors.add(self.user.author_profile)

        # Act
        entry = self._get_entry(self.grant_comment_entry.id)

        # Assert
        authors = entry["related_work"]["authors"]
        self.assertEqual(len(authors), 1)
        self.assertEqual(authors[0]["id"], self.user.author_profile.id)


class ActivityFeedRelatedWorkPrefetchTests(ActivityFeedRelatedWorkTests):
    """Ensure related_work serialization avoids N+1 queries."""

    def setUp(self):
        super().setUp()
        # Arrange: multiple entries on the same unified documents
        self.shared_grant_comment_2 = _make_feed_entry(
            RhCommentModel,
            object_id=10003,
            unified_document=self.grant_doc,
            user=self.user,
        )
        self.shared_grant_comment_3 = _make_feed_entry(
            RhCommentModel,
            object_id=10004,
            unified_document=self.grant_doc,
            user=self.user,
        )
        self.shared_prereg_comment_2 = _make_feed_entry(
            RhCommentModel,
            object_id=10005,
            unified_document=self.prereg_doc,
            user=self.user,
        )

    def _activity_feed_query_count(self):
        with CaptureQueriesContext(connection) as context:
            resp = self.client.get(ACTIVITY_LIST_URL)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        return len(context.captured_queries)

    def test_related_work_prefetch_does_not_scale_with_shared_documents(self):
        # Arrange
        baseline_query_count = self._activity_feed_query_count()

        for object_id in (10006, 10007, 10008):
            _make_feed_entry(
                RhCommentModel,
                object_id=object_id,
                unified_document=self.grant_doc,
                user=self.user,
            )

        # Act
        expanded_query_count = self._activity_feed_query_count()

        # Assert: extra rows on the same unified document should not re-fetch
        # related_work relations (only generic FK lookups for new content rows).
        self.assertLessEqual(expanded_query_count - baseline_query_count, 4)


class ActivityFeedListTests(ActivityFeedBaseTests):
    """Test the base list endpoint returns all content types."""

    def test_returns_all_entries(self):
        ai_user = User.objects.create(
            email=AI_EXPERT_EMAIL,
            first_name="AI",
            last_name="Expert",
            is_official_account=True,
        )
        post_ct = ContentType.objects.get_for_model(ResearchhubPost)
        thread = RhCommentThreadModel.objects.create(
            thread_type=COMMUNITY_REVIEW,
            content_type=post_ct,
            object_id=self.prereg_post.id,
            created_by=self.user,
        )
        ai_comment = RhCommentModel.objects.create(
            comment_content_json={"ops": [{"insert": "AI review"}]},
            comment_type=COMMUNITY_REVIEW,
            created_by=ai_user,
            thread=thread,
        )
        comment_ct = ContentType.objects.get_for_model(RhCommentModel)
        ai_entry = FeedEntry.objects.create(
            content_type=comment_ct,
            object_id=ai_comment.id,
            unified_document=self.prereg_doc,
            user=ai_user,
            action="PUBLISH",
            action_date=timezone.now(),
            content={},
            metrics={},
        )

        resp = self.client.get(ACTIVITY_LIST_URL)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        ids = {e["id"] for e in resp.data["results"]}
        self.assertNotIn(ai_entry.id, ids)
        self.assertEqual(
            ids,
            {
                self.prereg_entry.id,
                self.grant_entry.id,
                self.discussion_entry.id,
            },
        )

    def test_readonly(self):
        resp = self.client.post(ACTIVITY_LIST_URL, {})
        self.assertEqual(
            resp.status_code,
            status.HTTP_405_METHOD_NOT_ALLOWED,
        )


class ActivityFeedDocumentTypeFilterTests(ActivityFeedBaseTests):
    """Test filtering by document_type query param."""

    def test_filter_preregistration(self):
        resp = self.client.get(ACTIVITY_LIST_URL, {"document_type": "PREREGISTRATION"})
        ids = {e["id"] for e in resp.data["results"]}
        self.assertEqual(ids, {self.prereg_entry.id})

    def test_filter_grant(self):
        resp = self.client.get(ACTIVITY_LIST_URL, {"document_type": "GRANT"})
        ids = {e["id"] for e in resp.data["results"]}
        self.assertEqual(ids, {self.grant_entry.id})

    def test_filter_case_insensitive(self):
        resp = self.client.get(ACTIVITY_LIST_URL, {"document_type": "grant"})
        ids = {e["id"] for e in resp.data["results"]}
        self.assertEqual(ids, {self.grant_entry.id})

    def test_no_filter_returns_all(self):
        resp = self.client.get(ACTIVITY_LIST_URL)
        self.assertEqual(len(resp.data["results"]), 3)


class ActivityFeedOrderingTests(ActivityFeedBaseTests):
    """Test that results are ordered by action_date descending."""

    def test_ordered_by_action_date_desc(self):
        now = timezone.now()
        old = _make_feed_entry(
            ResearchhubPost,
            self.prereg_post.id,
            self.prereg_doc,
            action_date=now - timezone.timedelta(days=10),
        )
        new = _make_feed_entry(
            ResearchhubPost,
            self.grant_post.id,
            self.grant_doc,
            action_date=now + timezone.timedelta(seconds=5),
        )

        resp = self.client.get(ACTIVITY_LIST_URL)
        ids = [e["id"] for e in resp.data["results"]]
        self.assertLess(ids.index(new.id), ids.index(old.id))


class ActivityFeedGrantFilterTests(AWSMockTestCase):
    """Test ?grant_id= filtering across grant + preregistration documents."""

    def setUp(self):
        super().setUp()
        self.user = create_test_user()
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

        # Grant document + post + Grant object
        self.grant_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=GRANT,
        )
        self.grant_post = ResearchhubPost.objects.create(
            title="My Grant",
            created_by=self.user,
            document_type=GRANT,
            unified_document=self.grant_doc,
        )
        self.grant = Grant.objects.create(
            created_by=self.user,
            unified_document=self.grant_doc,
            amount=5000,
            currency="USD",
            status=Grant.OPEN,
        )

        # Preregistration that applied to this grant
        self.prereg_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION,
        )
        self.prereg_post = ResearchhubPost.objects.create(
            title="Applied Prereg",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=self.prereg_doc,
        )
        GrantApplication.objects.create(
            grant=self.grant,
            preregistration_post=self.prereg_post,
            applicant=self.user,
        )

        # Unrelated preregistration (NOT applied to grant)
        self.unrelated_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION,
        )
        self.unrelated_post = ResearchhubPost.objects.create(
            title="Unrelated Prereg",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=self.unrelated_doc,
        )

        # Feed entries: grant post, applied prereg post, unrelated post
        self.grant_entry = _make_feed_entry(
            ResearchhubPost,
            self.grant_post.id,
            self.grant_doc,
            user=self.user,
        )
        self.prereg_entry = _make_feed_entry(
            ResearchhubPost,
            self.prereg_post.id,
            self.prereg_doc,
            user=self.user,
        )
        self.unrelated_entry = _make_feed_entry(
            ResearchhubPost,
            self.unrelated_post.id,
            self.unrelated_doc,
            user=self.user,
        )

    def test_grant_filter_includes_grant_and_applied_prereg(self):
        resp = self.client.get(ACTIVITY_LIST_URL, {"grant_id": self.grant.id})
        ids = {e["id"] for e in resp.data["results"]}
        self.assertIn(self.grant_entry.id, ids)
        self.assertIn(self.prereg_entry.id, ids)
        self.assertNotIn(self.unrelated_entry.id, ids)

    def test_grant_filter_includes_comment_on_prereg(self):
        """Peer-review comment on a preregistration applied to
        this grant must appear in grant-filtered activity."""
        comment_entry = _make_feed_entry(
            RhCommentModel,
            object_id=9999,
            unified_document=self.prereg_doc,
            user=self.user,
        )
        resp = self.client.get(ACTIVITY_LIST_URL, {"grant_id": self.grant.id})
        ids = {e["id"] for e in resp.data["results"]}
        self.assertIn(comment_entry.id, ids)

    def test_grant_filter_includes_comment_on_grant(self):
        """Comment on the grant document itself must appear."""
        comment_entry = _make_feed_entry(
            RhCommentModel,
            object_id=8888,
            unified_document=self.grant_doc,
            user=self.user,
        )
        resp = self.client.get(ACTIVITY_LIST_URL, {"grant_id": self.grant.id})
        ids = {e["id"] for e in resp.data["results"]}
        self.assertIn(comment_entry.id, ids)

    def test_grant_filter_nonexistent_grant(self):
        resp = self.client.get(ACTIVITY_LIST_URL, {"grant_id": 99999})
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(len(resp.data["results"]), 0)

    def test_grant_with_no_applications(self):
        """Grant with no applications still shows the grant's own activity."""
        empty_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=GRANT,
        )
        empty_post = ResearchhubPost.objects.create(
            title="Empty Grant Post",
            created_by=self.user,
            document_type=GRANT,
            unified_document=empty_doc,
        )
        empty_grant = Grant.objects.create(
            created_by=self.user,
            unified_document=empty_doc,
            amount=100,
            currency="USD",
            status=Grant.OPEN,
        )
        grant_entry = _make_feed_entry(
            ResearchhubPost,
            empty_post.id,
            empty_doc,
            user=self.user,
        )
        resp = self.client.get(ACTIVITY_LIST_URL, {"grant_id": empty_grant.id})
        ids = {e["id"] for e in resp.data["results"]}
        self.assertEqual(ids, {grant_entry.id})


class ActivityFeedDocumentFilterTests(ActivityFeedBaseTests):
    """Test ?unified_document_id= filtering to one document's activity."""

    def test_document_filter_returns_only_that_documents_entries(self):
        # Arrange
        comment_entry = _make_feed_entry(
            RhCommentModel,
            object_id=7777,
            unified_document=self.prereg_doc,
            user=self.user,
        )

        # Act
        resp = self.client.get(
            ACTIVITY_LIST_URL, {"unified_document_id": self.prereg_doc.id}
        )

        # Assert
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        ids = {e["id"] for e in resp.data["results"]}
        self.assertEqual(ids, {self.prereg_entry.id, comment_entry.id})

    def test_document_filter_invalid_id_returns_empty(self):
        # Act
        resp = self.client.get(ACTIVITY_LIST_URL, {"unified_document_id": "abc"})

        # Assert
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data["results"], [])

    @patch("feed.views.activity_feed_view.cache")
    def test_document_filter_skips_shared_cache(self, mock_cache):
        # Act
        resp = self.client.get(
            ACTIVITY_LIST_URL,
            {"unified_document_id": self.prereg_doc.id, "page": 1},
        )

        # Assert
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        mock_cache.get.assert_not_called()
        mock_cache.set.assert_not_called()


class ActivityFeedContentTypeFilterTests(ActivityFeedBaseTests):
    """Test ?content_type= and ?comment_type= filtering."""

    def setUp(self):
        super().setUp()
        self.comment_entry = _make_feed_entry(
            RhCommentModel,
            object_id=7777,
            unified_document=self.prereg_doc,
            user=self.user,
        )

    def test_filter_comments_only(self):
        resp = self.client.get(
            ACTIVITY_LIST_URL,
            {"content_type": "RHCOMMENTMODEL"},
        )
        ids = {e["id"] for e in resp.data["results"]}
        self.assertEqual(ids, {self.comment_entry.id})

    def test_filter_posts_only(self):
        resp = self.client.get(
            ACTIVITY_LIST_URL,
            {"content_type": "RESEARCHHUBPOST"},
        )
        ids = {e["id"] for e in resp.data["results"]}
        self.assertTrue(all(e.id not in ids for e in [self.comment_entry]))
        self.assertIn(self.prereg_entry.id, ids)

    def test_filter_case_insensitive(self):
        resp = self.client.get(
            ACTIVITY_LIST_URL,
            {"content_type": "rhcommentmodel"},
        )
        ids = {e["id"] for e in resp.data["results"]}
        self.assertEqual(ids, {self.comment_entry.id})

    def test_invalid_content_type_returns_empty(self):
        resp = self.client.get(
            ACTIVITY_LIST_URL,
            {"content_type": "NONEXISTENT"},
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(len(resp.data["results"]), 0)

    def test_filters_by_comment_type(self):
        """The activity feed narrows to the requested comment types."""
        # Arrange
        _, author_update_entry = _make_comment_feed_entry(
            self.user, self.prereg_doc, self.prereg_post, AUTHOR_UPDATE
        )
        _, review_entry = _make_comment_feed_entry(
            self.user, self.prereg_doc, self.prereg_post, COMMUNITY_REVIEW
        )
        _make_comment_feed_entry(
            self.user, self.prereg_doc, self.prereg_post, GENERIC_COMMENT
        )

        # Act
        resp = self.client.get(
            ACTIVITY_LIST_URL,
            {"comment_type": [AUTHOR_UPDATE, COMMUNITY_REVIEW]},
        )

        # Assert
        ids = {e["id"] for e in resp.data["results"]}
        self.assertEqual(ids, {author_update_entry.id, review_entry.id})

    def test_combined_grant_and_content_type(self):
        """grant_id + content_type should intersect both filters."""
        grant_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=GRANT,
        )
        grant_post = ResearchhubPost.objects.create(
            title="CT Grant",
            created_by=self.user,
            document_type=GRANT,
            unified_document=grant_doc,
        )
        grant = Grant.objects.create(
            created_by=self.user,
            unified_document=grant_doc,
            amount=1000,
            currency="USD",
            status=Grant.OPEN,
        )
        post_entry = _make_feed_entry(
            ResearchhubPost,
            grant_post.id,
            grant_doc,
            user=self.user,
        )
        comment_entry = _make_feed_entry(
            RhCommentModel,
            object_id=6666,
            unified_document=grant_doc,
            user=self.user,
        )

        resp = self.client.get(
            ACTIVITY_LIST_URL,
            {
                "grant_id": grant.id,
                "content_type": "RHCOMMENTMODEL",
            },
        )
        ids = {e["id"] for e in resp.data["results"]}
        self.assertIn(comment_entry.id, ids)
        self.assertNotIn(post_entry.id, ids)


class ActivityFeedScopeGrantsTests(AWSMockTestCase):
    """Test ?scope=grants returns all grant-related activity."""

    def setUp(self):
        super().setUp()
        self.user = create_test_user()
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

        # Grant A with an applied preregistration
        self.grant_a_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=GRANT,
        )
        self.grant_a_post = ResearchhubPost.objects.create(
            title="Grant A",
            created_by=self.user,
            document_type=GRANT,
            unified_document=self.grant_a_doc,
        )
        self.grant_a = Grant.objects.create(
            created_by=self.user,
            unified_document=self.grant_a_doc,
            amount=1000,
            currency="USD",
            status=Grant.OPEN,
        )
        self.prereg_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION,
        )
        self.prereg_post = ResearchhubPost.objects.create(
            title="Prereg for Grant A",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=self.prereg_doc,
        )
        GrantApplication.objects.create(
            grant=self.grant_a,
            preregistration_post=self.prereg_post,
            applicant=self.user,
        )

        # Grant B with no applications
        self.grant_b_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=GRANT,
        )
        self.grant_b_post = ResearchhubPost.objects.create(
            title="Grant B",
            created_by=self.user,
            document_type=GRANT,
            unified_document=self.grant_b_doc,
        )
        Grant.objects.create(
            created_by=self.user,
            unified_document=self.grant_b_doc,
            amount=2000,
            currency="USD",
            status=Grant.OPEN,
        )

        # Unrelated discussion (should be excluded)
        self.disc_doc = ResearchhubUnifiedDocument.objects.create(
            document_type="DISCUSSION",
        )
        self.disc_post = ResearchhubPost.objects.create(
            title="Discussion",
            created_by=self.user,
            document_type="DISCUSSION",
            unified_document=self.disc_doc,
        )

        # Unrelated prereg NOT applied to any grant
        self.lone_prereg_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION,
        )
        self.lone_prereg_post = ResearchhubPost.objects.create(
            title="Lone Prereg",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=self.lone_prereg_doc,
        )

        # Feed entries
        self.grant_a_entry = _make_feed_entry(
            ResearchhubPost,
            self.grant_a_post.id,
            self.grant_a_doc,
            user=self.user,
        )
        self.prereg_entry = _make_feed_entry(
            ResearchhubPost,
            self.prereg_post.id,
            self.prereg_doc,
            user=self.user,
        )
        self.grant_b_entry = _make_feed_entry(
            ResearchhubPost,
            self.grant_b_post.id,
            self.grant_b_doc,
            user=self.user,
        )
        self.disc_entry = _make_feed_entry(
            ResearchhubPost,
            self.disc_post.id,
            self.disc_doc,
            user=self.user,
        )
        self.lone_prereg_entry = _make_feed_entry(
            ResearchhubPost,
            self.lone_prereg_post.id,
            self.lone_prereg_doc,
            user=self.user,
        )

    def test_scope_grants_includes_all_grants_and_applied_preregs(
        self,
    ):
        resp = self.client.get(ACTIVITY_LIST_URL, {"scope": "grants"})
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        ids = {e["id"] for e in resp.data["results"]}
        self.assertIn(self.grant_a_entry.id, ids)
        self.assertIn(self.grant_b_entry.id, ids)
        self.assertIn(self.prereg_entry.id, ids)

    def test_scope_grants_excludes_unrelated(self):
        resp = self.client.get(ACTIVITY_LIST_URL, {"scope": "grants"})
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        ids = {e["id"] for e in resp.data["results"]}
        self.assertNotIn(self.disc_entry.id, ids)
        self.assertNotIn(self.lone_prereg_entry.id, ids)

    def test_scope_grants_includes_comments(self):
        """Comments on any grant-related doc should appear."""
        comment_on_grant = _make_feed_entry(
            RhCommentModel,
            object_id=5555,
            unified_document=self.grant_a_doc,
            user=self.user,
        )
        comment_on_prereg = _make_feed_entry(
            RhCommentModel,
            object_id=4444,
            unified_document=self.prereg_doc,
            user=self.user,
        )
        resp = self.client.get(ACTIVITY_LIST_URL, {"scope": "grants"})
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        ids = {e["id"] for e in resp.data["results"]}
        self.assertIn(comment_on_grant.id, ids)
        self.assertIn(comment_on_prereg.id, ids)

    def test_scope_grants_combined_with_content_type(self):
        """scope=grants + content_type should intersect."""
        comment_entry = _make_feed_entry(
            RhCommentModel,
            object_id=3333,
            unified_document=self.grant_b_doc,
            user=self.user,
        )
        resp = self.client.get(
            ACTIVITY_LIST_URL,
            {"scope": "grants", "content_type": "RHCOMMENTMODEL"},
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        ids = {e["id"] for e in resp.data["results"]}
        self.assertIn(comment_entry.id, ids)
        self.assertNotIn(self.grant_a_entry.id, ids)
        self.assertNotIn(self.grant_b_entry.id, ids)

    def test_scope_case_insensitive(self):
        resp = self.client.get(ACTIVITY_LIST_URL, {"scope": "GRANTS"})
        ids = {e["id"] for e in resp.data["results"]}
        self.assertIn(self.grant_a_entry.id, ids)


class ActivityFeedActionDateOrderingTests(AWSMockTestCase):
    """Verify sorting uses action_date, not created_date."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.user = create_test_user()
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def test_action_date_determines_order_not_created_date(self):
        """An entry created later but with an older action_date
        should appear after an entry with a newer action_date."""
        now = timezone.now()

        doc_a = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION,
        )
        post_a = ResearchhubPost.objects.create(
            title="Post A",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=doc_a,
        )

        doc_b = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION,
        )
        post_b = ResearchhubPost.objects.create(
            title="Post B",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=doc_b,
        )

        # entry_old: created_date is "now" but action_date is old
        entry_old = _make_feed_entry(
            ResearchhubPost,
            post_a.id,
            doc_a,
            user=self.user,
            action_date=now - timezone.timedelta(days=30),
        )

        # entry_new: created_date is also "now" but action_date
        # is recent
        entry_new = _make_feed_entry(
            ResearchhubPost,
            post_b.id,
            doc_b,
            user=self.user,
            action_date=now - timezone.timedelta(minutes=5),
        )

        resp = self.client.get(ACTIVITY_LIST_URL)
        ids = [e["id"] for e in resp.data["results"]]
        self.assertLess(
            ids.index(entry_new.id),
            ids.index(entry_old.id),
        )


@override_settings(CELERY_TASK_ALWAYS_EAGER=False)
class ActivityFeedPeerReviewFilterTests(AWSMockTestCase):
    """
    Test that `peer_reviews` scope returns all feed entries for documents
    that have peer review comments.
    """

    def setUp(self):
        super().setUp()
        self.user = create_test_user()
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

        self.doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION,
        )
        self.post = ResearchhubPost.objects.create(
            title="Test Post",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=self.doc,
        )

        post_ct = ContentType.objects.get_for_model(ResearchhubPost)
        thread = RhCommentThreadModel.objects.create(
            thread_type=PEER_REVIEW,
            content_type=post_ct,
            object_id=self.post.id,
            created_by=self.user,
        )

        self.peer_review_comment = RhCommentModel.objects.create(
            comment_content_json={"ops": [{"insert": "peer review"}]},
            comment_type=PEER_REVIEW,
            created_by=self.user,
            thread=thread,
        )
        self.community_review_comment = RhCommentModel.objects.create(
            comment_content_json={"ops": [{"insert": "community review"}]},
            comment_type=COMMUNITY_REVIEW,
            created_by=self.user,
            thread=thread,
        )
        self.generic_comment = RhCommentModel.objects.create(
            comment_content_json={"ops": [{"insert": "generic comment"}]},
            comment_type=GENERIC_COMMENT,
            created_by=self.user,
            thread=thread,
        )

        # Manually create feed entries (bypassing signals)
        comment_ct = ContentType.objects.get_for_model(RhCommentModel)
        self.peer_review_entry = FeedEntry.objects.create(
            content_type=comment_ct,
            object_id=self.peer_review_comment.id,
            unified_document=self.doc,
            user=self.user,
            action="PUBLISH",
            action_date=timezone.now(),
            content={},
            metrics={},
        )
        self.community_review_entry = FeedEntry.objects.create(
            content_type=comment_ct,
            object_id=self.community_review_comment.id,
            unified_document=self.doc,
            user=self.user,
            action="PUBLISH",
            action_date=timezone.now(),
            content={},
            metrics={},
        )
        self.generic_comment_entry = FeedEntry.objects.create(
            content_type=comment_ct,
            object_id=self.generic_comment.id,
            unified_document=self.doc,
            user=self.user,
            action="PUBLISH",
            action_date=timezone.now(),
            content={},
            metrics={},
        )
        self.post_entry = _make_feed_entry(
            ResearchhubPost,
            self.post.id,
            self.doc,
            user=self.user,
        )

        # Unrelated document with NO peer reviews (should be excluded)
        self.unrelated_doc = ResearchhubUnifiedDocument.objects.create(
            document_type="DISCUSSION",
        )
        self.unrelated_post = ResearchhubPost.objects.create(
            title="Unrelated Post",
            created_by=self.user,
            document_type="DISCUSSION",
            unified_document=self.unrelated_doc,
        )
        self.unrelated_entry = _make_feed_entry(
            ResearchhubPost,
            self.unrelated_post.id,
            self.unrelated_doc,
            user=self.user,
        )

    def test_scope_peer_reviews_returns_only_peer_review_entries(self):
        """
        Only feed entries that are peer review comments (PEER_REVIEW or
        COMMUNITY_REVIEW) should be returned.
        """
        # Act
        resp = self.client.get(ACTIVITY_LIST_URL, {"scope": "peer_reviews"})

        # Assert
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        ids = {e["id"] for e in resp.data["results"]}
        self.assertIn(self.peer_review_entry.id, ids)
        self.assertIn(self.community_review_entry.id, ids)
        self.assertNotIn(self.generic_comment_entry.id, ids)
        self.assertNotIn(self.post_entry.id, ids)

    def test_scope_peer_reviews_excludes_unrelated_documents(self):
        """
        Documents without peer reviews should not appear.
        """
        # Act
        resp = self.client.get(ACTIVITY_LIST_URL, {"scope": "peer_reviews"})

        # Assert
        ids = {e["id"] for e in resp.data["results"]}
        self.assertNotIn(self.unrelated_entry.id, ids)

    def test_scope_peer_reviews_empty_when_none_exist(self):
        # Arrange
        FeedEntry.objects.all().delete()

        # Act
        resp = self.client.get(ACTIVITY_LIST_URL, {"scope": "peer_reviews"})

        # Assert
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(len(resp.data["results"]), 0)


def _make_comment_feed_entry(user, unified_document, target, comment_type):
    """Create a comment on `target` and a matching feed entry."""
    thread = RhCommentThreadModel.objects.create(
        thread_type=comment_type,
        content_type=ContentType.objects.get_for_model(target),
        object_id=target.id,
        created_by=user,
    )
    comment = RhCommentModel.objects.create(
        comment_content_json={"ops": [{"insert": comment_type}]},
        comment_type=comment_type,
        created_by=user,
        thread=thread,
    )
    entry = _make_feed_entry(
        RhCommentModel,
        comment.id,
        unified_document,
        user=user,
    )
    return comment, entry


class ActivityFeedReviewThreadTests(ActivityFeedBaseTests):
    """Replies anywhere under a peer review say so, as cards send them to Reviews."""

    def _comment_entry(self, thread, comment_type, parent=None):
        comment = RhCommentModel.objects.create(
            comment_content_json={"ops": [{"insert": comment_type}]},
            comment_type=comment_type,
            created_by=self.user,
            thread=thread,
            parent=parent,
        )
        entry = _make_feed_entry(
            RhCommentModel, comment.id, self.prereg_doc, user=self.user
        )
        ct = ContentType.objects.get_for_model(RhCommentModel)
        entry.content = serialize_feed_item(comment, ct)
        entry.save(update_fields=["content"])
        return comment

    def _thread(self, thread_type):
        return RhCommentThreadModel.objects.create(
            thread_type=thread_type,
            content_type=ContentType.objects.get_for_model(ResearchhubPost),
            object_id=self.prereg_post.id,
            created_by=self.user,
        )

    def test_marks_deep_replies_under_a_review(self):
        # Arrange
        review_thread = self._thread(PEER_REVIEW)
        review = self._comment_entry(review_thread, PEER_REVIEW)
        reply = self._comment_entry(review_thread, GENERIC_COMMENT, parent=review)
        deep = self._comment_entry(review_thread, GENERIC_COMMENT, parent=reply)
        other = self._comment_entry(self._thread(GENERIC_COMMENT), GENERIC_COMMENT)

        # Act
        resp = self.client.get(ACTIVITY_LIST_URL, {"scope": "all"})

        # Assert
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        by_id = {
            r["content_object"].get("id"): r["content_object"]
            for r in resp.data["results"]
            if r["content_type"] == "RHCOMMENTMODEL"
        }
        self.assertTrue(by_id[reply.id].get("in_review_thread"))
        self.assertTrue(by_id[deep.id].get("in_review_thread"))
        self.assertNotIn("in_review_thread", by_id[review.id])
        self.assertNotIn("in_review_thread", by_id[other.id])


class ActivityFeedContentExclusionTests(AWSMockTestCase):
    """Paper activity is excluded; peer reviews are proposal-only."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.user = create_test_user("activity_exclusion")
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

        self.prereg_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION,
        )
        self.prereg_post = ResearchhubPost.objects.create(
            title="Proposal",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=self.prereg_doc,
        )

        self.discussion_doc = ResearchhubUnifiedDocument.objects.create(
            document_type="DISCUSSION",
        )
        self.discussion_post = ResearchhubPost.objects.create(
            title="Discussion",
            created_by=self.user,
            document_type="DISCUSSION",
            unified_document=self.discussion_doc,
        )

        self.paper_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PAPER,
        )
        self.paper = Paper.objects.create(
            title="Preprint",
            unified_document=self.paper_doc,
        )

        _, self.proposal_review_entry = _make_comment_feed_entry(
            self.user, self.prereg_doc, self.prereg_post, PEER_REVIEW
        )
        _, self.discussion_review_entry = _make_comment_feed_entry(
            self.user, self.discussion_doc, self.discussion_post, PEER_REVIEW
        )
        _, self.paper_review_entry = _make_comment_feed_entry(
            self.user, self.paper_doc, self.paper, PEER_REVIEW
        )
        _, self.proposal_comment_entry = _make_comment_feed_entry(
            self.user, self.prereg_doc, self.prereg_post, GENERIC_COMMENT
        )
        _, self.paper_comment_entry = _make_comment_feed_entry(
            self.user, self.paper_doc, self.paper, GENERIC_COMMENT
        )

        self.proposal_bounty_fa = FundingActivity.objects.create(
            funder=self.user,
            source_type=FundingActivity.BOUNTY_PAYOUT,
            total_amount=Decimal(25),
            total_usd_cents=500,
            unified_document=self.prereg_doc,
            activity_date=timezone.now(),
            source_content_type=ContentType.objects.get_for_model(ResearchhubPost),
            source_object_id=self.prereg_post.id,
        )
        self.proposal_bounty_entry = _make_feed_entry(
            FundingActivity,
            self.proposal_bounty_fa.id,
            self.prereg_doc,
            user=self.user,
        )

        self.paper_bounty_fa = FundingActivity.objects.create(
            funder=self.user,
            source_type=FundingActivity.BOUNTY_PAYOUT,
            total_amount=Decimal(10),
            total_usd_cents=200,
            unified_document=self.paper_doc,
            activity_date=timezone.now(),
            source_content_type=ContentType.objects.get_for_model(Paper),
            source_object_id=self.paper.id,
        )
        self.paper_bounty_entry = _make_feed_entry(
            FundingActivity,
            self.paper_bounty_fa.id,
            self.paper_doc,
            user=self.user,
        )

        self.discussion_post_entry = _make_feed_entry(
            ResearchhubPost,
            self.discussion_post.id,
            self.discussion_doc,
            user=self.user,
        )

    def _ids(self, params=None):
        resp = self.client.get(ACTIVITY_LIST_URL, params or {})
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        return {entry["id"] for entry in resp.data["results"]}

    def test_unscoped_keeps_proposal_peer_reviews_and_drops_others(self):
        # Act
        ids = self._ids()

        # Assert
        self.assertIn(self.proposal_review_entry.id, ids)
        self.assertNotIn(self.discussion_review_entry.id, ids)
        self.assertNotIn(self.paper_review_entry.id, ids)

    def test_unscoped_excludes_paper_comments_and_bounties(self):
        # Act
        ids = self._ids()

        # Assert
        self.assertIn(self.proposal_comment_entry.id, ids)
        self.assertIn(self.proposal_bounty_entry.id, ids)
        self.assertIn(self.discussion_post_entry.id, ids)
        self.assertNotIn(self.paper_comment_entry.id, ids)
        self.assertNotIn(self.paper_bounty_entry.id, ids)

    def test_peer_reviews_scope_only_returns_proposal_reviews(self):
        # Act
        ids = self._ids({"scope": "peer_reviews"})

        # Assert
        self.assertIn(self.proposal_review_entry.id, ids)
        self.assertNotIn(self.discussion_review_entry.id, ids)
        self.assertNotIn(self.paper_review_entry.id, ids)
        self.assertNotIn(self.proposal_comment_entry.id, ids)

    def test_financial_scope_excludes_paper_bounty_payouts(self):
        # Act
        ids = self._ids({"scope": "financial"})

        # Assert
        self.assertIn(self.proposal_bounty_entry.id, ids)
        self.assertNotIn(self.paper_bounty_entry.id, ids)


class ActivityFeedFinancialScopeTests(AWSMockTestCase):
    """
    Test financial scope returns fundraise contribution activities.
    """

    def setUp(self):
        super().setUp()
        self.user = create_test_user()
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

        RscExchangeRate.objects.create(
            price_source=COIN_GECKO,
            rate=3.0,
            real_rate=3.0,
            target_currency=USD,
        )

        self.proposal_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION,
        )
        self.proposal_post = ResearchhubPost.objects.create(
            title="Funding Proposal",
            created_by=self.user,
            document_type=PREREGISTRATION,
            unified_document=self.proposal_doc,
        )
        self.fundraise = Fundraise.objects.create(
            unified_document=self.proposal_doc,
            created_by=self.user,
            goal_amount=Decimal("1000.00"),
            goal_currency="USD",
            status=Fundraise.OPEN,
        )

        fundraise_ct = ContentType.objects.get_for_model(Fundraise)
        self.rsc_contribution = Purchase.objects.create(
            user=self.user,
            content_type=fundraise_ct,
            object_id=self.fundraise.id,
            purchase_type=Purchase.FUNDRAISE_CONTRIBUTION,
            purchase_method=Purchase.OFF_CHAIN,
            amount="100",
        )
        self.usd_contribution = UsdFundraiseContribution.objects.create(
            user=self.user,
            fundraise=self.fundraise,
            amount_cents=5500,
            fee_cents=495,
            origin_fund_id="test-origin",
            destination_org_id="test-destination",
        )

        self.rsc_entry = _make_feed_entry(
            Purchase,
            self.rsc_contribution.id,
            self.proposal_doc,
            user=self.user,
        )
        self.usd_entry = _make_feed_entry(
            UsdFundraiseContribution,
            self.usd_contribution.id,
            self.proposal_doc,
            user=self.user,
        )

        self.unrelated_doc = ResearchhubUnifiedDocument.objects.create(
            document_type="DISCUSSION",
        )
        self.unrelated_post = ResearchhubPost.objects.create(
            title="Unrelated Discussion",
            created_by=self.user,
            document_type="DISCUSSION",
            unified_document=self.unrelated_doc,
        )
        self.unrelated_entry = _make_feed_entry(
            ResearchhubPost,
            self.unrelated_post.id,
            self.unrelated_doc,
            user=self.user,
        )

        post_ct = ContentType.objects.get_for_model(ResearchhubPost)
        self.boost_purchase = Purchase.objects.create(
            user=self.user,
            content_type=post_ct,
            object_id=self.unrelated_post.id,
            purchase_type=Purchase.BOOST,
            purchase_method=Purchase.OFF_CHAIN,
            amount="10",
        )
        self.boost_entry = _make_feed_entry(
            Purchase,
            self.boost_purchase.id,
            self.unrelated_doc,
            user=self.user,
        )

        self.grant_doc = ResearchhubUnifiedDocument.objects.create(
            document_type=GRANT,
        )
        self.grant_post = ResearchhubPost.objects.create(
            title="Approved Grant",
            created_by=self.user,
            document_type=GRANT,
            unified_document=self.grant_doc,
        )
        self.grant = Grant.objects.create(
            created_by=self.user,
            unified_document=self.grant_doc,
            amount=5000,
            currency="USD",
            status=Grant.OPEN,
        )
        self.funding_pool = FundingPool.objects.create(
            grant=self.grant, created_by=self.user
        )
        pool_ct = ContentType.objects.get_for_model(FundingPool)
        self.pool_contribution = Purchase.objects.create(
            user=self.user,
            content_type=pool_ct,
            object_id=self.funding_pool.id,
            purchase_type=Purchase.FUNDING_POOL_CONTRIBUTION,
            purchase_method=Purchase.OFF_CHAIN,
            amount="75",
        )
        self.pool_entry = _make_feed_entry(
            Purchase,
            self.pool_contribution.id,
            self.grant_doc,
            user=self.user,
        )
        self.grant_entry = _make_feed_entry(
            ResearchhubPost,
            self.grant_post.id,
            self.grant_doc,
            user=self.user,
        )

        self.bounty_fa = FundingActivity.objects.create(
            funder=self.user,
            source_type=FundingActivity.BOUNTY_PAYOUT,
            total_amount=Decimal(25),
            total_usd_cents=500,
            unified_document=self.proposal_doc,
            activity_date=timezone.now(),
            source_content_type=ContentType.objects.get_for_model(Purchase),
            source_object_id=self.rsc_contribution.id,
        )
        self.bounty_fa_entry = _make_feed_entry(
            FundingActivity,
            self.bounty_fa.id,
            self.proposal_doc,
            user=self.user,
        )

        self.tip_review_fa = FundingActivity.objects.create(
            funder=self.user,
            source_type=FundingActivity.TIP_REVIEW,
            total_amount=Decimal(20),
            total_usd_cents=400,
            unified_document=self.proposal_doc,
            activity_date=timezone.now(),
            source_content_type=ContentType.objects.get_for_model(
                UsdFundraiseContribution
            ),
            source_object_id=self.usd_contribution.id,
        )
        self.tip_review_fa_entry = _make_feed_entry(
            FundingActivity,
            self.tip_review_fa.id,
            self.proposal_doc,
            user=self.user,
        )

        self.tip_document_fa = FundingActivity.objects.create(
            funder=self.user,
            source_type=FundingActivity.TIP_DOCUMENT,
            total_amount=Decimal(10),
            total_usd_cents=200,
            unified_document=self.unrelated_doc,
            activity_date=timezone.now(),
            source_content_type=ContentType.objects.get_for_model(Purchase),
            source_object_id=self.boost_purchase.id,
        )
        self.tip_document_fa_entry = _make_feed_entry(
            FundingActivity,
            self.tip_document_fa.id,
            self.unrelated_doc,
            user=self.user,
        )

        self.fully_funded_fundraise = Fundraise.objects.create(
            unified_document=self.proposal_doc,
            created_by=self.user,
            goal_amount=Decimal("500.00"),
            goal_currency="USD",
            status=Fundraise.OPEN,
        )
        self.fully_funded_fundraise_entry = _make_feed_entry(
            Fundraise,
            self.fully_funded_fundraise.id,
            self.proposal_doc,
            user=self.user,
        )

    def test_scope_financial_includes_rsc_and_usd_contributions(self):
        # Act
        resp = self.client.get(ACTIVITY_LIST_URL, {"scope": "financial"})

        # Assert
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        ids = {entry["id"] for entry in resp.data["results"]}
        self.assertIn(self.rsc_entry.id, ids)
        self.assertIn(self.usd_entry.id, ids)
        self.assertIn(self.pool_entry.id, ids)
        self.assertNotIn(self.unrelated_entry.id, ids)
        self.assertNotIn(self.boost_entry.id, ids)

    def test_scope_financial_includes_fully_funded_fundraise_entries(self):
        # Act
        resp = self.client.get(ACTIVITY_LIST_URL, {"scope": "financial"})

        # Assert
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        ids = {entry["id"] for entry in resp.data["results"]}
        self.assertIn(self.fully_funded_fundraise_entry.id, ids)

    def test_scope_financial_includes_grant_post_entries(self):
        # Act
        resp = self.client.get(ACTIVITY_LIST_URL, {"scope": "financial"})

        # Assert
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        ids = {entry["id"] for entry in resp.data["results"]}
        self.assertIn(self.grant_entry.id, ids)
        self.assertNotIn(self.unrelated_entry.id, ids)

    def test_scope_financial_includes_bounty_and_tip_review_funding_activities(self):
        # Act
        resp = self.client.get(ACTIVITY_LIST_URL, {"scope": "financial"})

        # Assert
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        ids = {entry["id"] for entry in resp.data["results"]}
        self.assertIn(self.bounty_fa_entry.id, ids)
        self.assertIn(self.tip_review_fa_entry.id, ids)
        self.assertNotIn(self.tip_document_fa_entry.id, ids)

    def test_scope_financial_funding_activity_has_related_work(self):
        # Act
        resp = self.client.get(ACTIVITY_LIST_URL, {"scope": "financial"})

        # Assert
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        bounty_result = next(
            entry
            for entry in resp.data["results"]
            if entry["id"] == self.bounty_fa_entry.id
        )
        self.assertIsNotNone(bounty_result["related_work"])
        self.assertEqual(
            bounty_result["related_work"]["document_type"],
            PREREGISTRATION,
        )
        self.assertEqual(
            bounty_result["related_work"]["unified_document_id"],
            self.proposal_doc.id,
        )
        self.assertEqual(
            bounty_result["related_work"]["title"],
            self.proposal_post.title,
        )


class UserActivityAuthTests(APITestCase):
    """Access control for the user activity feed."""

    def setUp(self):
        super().setUp()
        self.user = create_test_user("activity_owner")
        self.other = create_test_user("activity_other", email="other@example.com")
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def test_requires_authentication(self):
        """The user activity feed rejects anonymous requests."""
        # Arrange
        self.client.force_authenticate(user=None)

        # Act
        resp = self.client.get(USER_ACTIVITY_URL, {"user_id": self.user.id})

        # Assert
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_rejects_request_for_another_user(self):
        """The user activity feed rejects reading another user's activity."""
        # Arrange
        self.client.force_authenticate(user=self.other)

        # Act
        resp = self.client.get(USER_ACTIVITY_URL, {"user_id": self.user.id})

        # Assert
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_allows_moderator_to_view_another_user(self):
        """A moderator may read another user's activity."""
        # Arrange
        moderator = create_random_authenticated_user("activity_mod", moderator=True)
        self.client.force_authenticate(user=moderator)

        # Act
        resp = self.client.get(USER_ACTIVITY_URL, {"user_id": self.user.id})

        # Assert
        self.assertEqual(resp.status_code, status.HTTP_200_OK)


class UserActivityFeedTests(APITestCase):
    """Activity on documents a user is involved with."""

    def setUp(self):
        super().setUp()
        self.user = create_test_user("funder", email="funder@example.com")
        self.other = create_test_user("other", email="other@example.com")
        self.applicant = create_test_user("applicant", email="applicant@example.com")
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)
        RscExchangeRate.objects.create(
            price_source=COIN_GECKO, rate=3.0, real_rate=3.0, target_currency=USD
        )

        grant_doc, _, self.created_grant_entry = _create_post_and_entry(
            self.user, GRANT, "Created Grant"
        )
        created_grant = _create_grant(self.user, grant_doc)
        _, applied_post, self.applied_prereg_entry = _create_post_and_entry(
            self.applicant, PREREGISTRATION, "Applied Prereg"
        )
        GrantApplication.objects.create(
            grant=created_grant,
            preregistration_post=applied_post,
            applicant=self.applicant,
        )
        self.grant_comment_entry = _make_feed_entry(
            RhCommentModel, 11111, grant_doc, user=self.applicant
        )

        contact_doc, _, self.contact_grant_entry = _create_post_and_entry(
            self.other, GRANT, "Contact Grant"
        )
        _create_grant(self.other, contact_doc).contacts.add(self.user)

        unrelated_doc, _, _ = _create_post_and_entry(
            self.other, GRANT, "Unrelated Grant"
        )
        _create_grant(self.other, unrelated_doc)

        pending_doc, _, _ = _create_post_and_entry(self.user, GRANT, "Pending Grant")
        _create_grant(self.user, pending_doc, status=Grant.PENDING)

        completed_doc, _, self.completed_grant_entry = _create_post_and_entry(
            self.user, GRANT, "Completed Grant"
        )
        _create_grant(self.user, completed_doc, status=Grant.COMPLETED)

        _, own_post, self.own_prereg_entry = _create_post_and_entry(
            self.user, PREREGISTRATION, "Own Prereg"
        )
        applied_grant_doc, _, self.applied_grant_entry = _create_post_and_entry(
            self.other, GRANT, "Applied Grant"
        )
        self.applied_grant = _create_grant(self.other, applied_grant_doc)
        GrantApplication.objects.create(
            grant=self.applied_grant,
            preregistration_post=own_post,
            applicant=self.user,
        )

        funded_doc, _, self.funded_prereg_entry = _create_post_and_entry(
            self.other, PREREGISTRATION, "Funded Prereg"
        )
        funded_fundraise = Fundraise.objects.create(
            unified_document=funded_doc,
            created_by=self.other,
            goal_amount=Decimal("1000.00"),
            goal_currency="USD",
            status=Fundraise.OPEN,
        )
        Purchase.objects.create(
            user=self.user,
            content_type=ContentType.objects.get_for_model(Fundraise),
            object_id=funded_fundraise.id,
            purchase_type=Purchase.FUNDRAISE_CONTRIBUTION,
            purchase_method=Purchase.OFF_CHAIN,
            amount="100",
        )

        _create_post_and_entry(self.applicant, PREREGISTRATION, "Lone Prereg")

    def test_returns_activity_on_involved_documents(self):
        """The feed includes involved documents and excludes unrelated ones."""
        # Act
        resp = self.client.get(USER_ACTIVITY_URL, {"user_id": self.user.id})

        # Assert
        ids = {entry["id"] for entry in resp.data["results"]}
        self.assertEqual(
            ids,
            {
                self.created_grant_entry.id,
                self.applied_prereg_entry.id,
                self.grant_comment_entry.id,
                self.contact_grant_entry.id,
                self.completed_grant_entry.id,
                self.own_prereg_entry.id,
                self.applied_grant_entry.id,
                self.funded_prereg_entry.id,
            },
        )
        self.assertEqual(resp.data["count"], len(ids))

    def test_defaults_to_the_requesting_user(self):
        """Without a user ID, the feed returns the requesting user's activity."""
        # Arrange
        explicit = self.client.get(USER_ACTIVITY_URL, {"user_id": self.user.id})

        # Act
        resp = self.client.get(USER_ACTIVITY_URL)

        # Assert
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(
            {entry["id"] for entry in resp.data["results"]},
            {entry["id"] for entry in explicit.data["results"]},
        )

    def test_hides_private_proposals_from_co_applicants(self):
        """The feed hides a co-applicant's private proposal."""
        # Arrange
        _, private_post, private_entry = _create_post_and_entry(
            self.applicant,
            PREREGISTRATION,
            "Private Proposal",
            is_public=False,
        )
        GrantApplication.objects.create(
            grant=self.applied_grant,
            preregistration_post=private_post,
            applicant=self.applicant,
        )

        # Act
        resp = self.client.get(USER_ACTIVITY_URL, {"user_id": self.user.id})

        # Assert
        ids = {entry["id"] for entry in resp.data["results"]}
        self.assertNotIn(private_entry.id, ids)


class AuthorActivityFeedTests(APITestCase):
    """Public activity credited to a specific author."""

    def setUp(self):
        super().setUp()
        self.author = create_test_user("profile_owner")
        self.coauthor = create_test_user("profile_coauthor", email="co@example.com")
        self.moderator = create_test_user("profile_mod", email="mod@example.com")
        self.client = APIClient()

        _, _, self.prereg_entry = _create_post_and_entry(
            self.author, PREREGISTRATION, "Owned Prereg"
        )
        self.prereg_entry.authors.add(self.author.author_profile)

        _, report_post, self.report_entry = _create_post_and_entry(
            self.moderator, REGISTERED_REPORT, "Published Report"
        )
        report_post.reset_post_authors(
            [self.author.author_profile.id, self.coauthor.author_profile.id]
        )
        self.report_entry.authors.add(
            self.author.author_profile, self.coauthor.author_profile
        )

    def _fetch_activity_for(self, user: User) -> Response:
        """Return the activity feed response for the user's author profile."""
        return self.client.get(
            AUTHOR_ACTIVITY_URL, {"author_id": user.author_profile.id}
        )

    def test_serves_anonymous_requests(self):
        """An anonymous visitor may read an author's public activity."""
        # Arrange
        self.client.force_authenticate(user=None)

        # Act
        response = self._fetch_activity_for(self.author)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            {entry["id"] for entry in response.data["results"]},
            {self.prereg_entry.id, self.report_entry.id},
        )

    def test_credits_published_work_to_authors_instead_of_publisher(self):
        """A report a moderator publishes reaches its authors, not the moderator."""
        # Act
        coauthor_response = self._fetch_activity_for(self.coauthor)
        moderator_response = self._fetch_activity_for(self.moderator)

        # Assert
        self.assertEqual(
            {entry["id"] for entry in coauthor_response.data["results"]},
            {self.report_entry.id},
        )
        self.assertEqual(
            coauthor_response.data["results"][0]["author"]["id"],
            self.author.author_profile.id,
        )
        self.assertEqual(moderator_response.data["results"], [])

    def test_credits_uncredited_work_to_its_publisher(self):
        """A post stored without credited authors reaches whoever published it."""
        # Arrange
        _, _, uncredited_entry = _create_post_and_entry(
            self.coauthor, PREREGISTRATION, "Uncredited Prereg"
        )

        # Act
        response = self._fetch_activity_for(self.coauthor)

        # Assert
        self.assertEqual(
            {entry["id"] for entry in response.data["results"]},
            {self.report_entry.id, uncredited_entry.id},
        )


class ActivityFeedCacheTests(ActivityFeedBaseTests):
    """Public warm-cache behavior for the unscoped activity feed."""

    @patch("feed.views.activity_feed_view.cache")
    def test_authenticated_non_mod_uses_cache(self, mock_cache):
        # Arrange
        mock_cache.get.return_value = {
            "next": None,
            "previous": None,
            "results": [{"id": self.prereg_entry.id, "content_object": {"id": 1}}],
        }

        # Act
        response = self.client.get(ACTIVITY_LIST_URL, {"page": 1, "page_size": 20})

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(mock_cache.get.called)
        self.assertFalse(mock_cache.set.called)

    @patch("feed.views.activity_feed_view.cache")
    def test_moderator_uses_cache(self, mock_cache):
        # Arrange
        mock_cache.get.return_value = {
            "next": None,
            "previous": None,
            "results": [{"id": self.prereg_entry.id, "content_object": {"id": 1}}],
        }
        moderator = create_random_authenticated_user(
            "activity_cache_mod", moderator=True
        )
        mod_client = APIClient()
        mod_client.force_authenticate(user=moderator)

        # Act
        response = mod_client.get(ACTIVITY_LIST_URL, {"page": 1, "page_size": 20})

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(mock_cache.get.called)
        self.assertFalse(mock_cache.set.called)

    @patch("feed.views.activity_feed_view.cache")
    def test_hub_editor_uses_cache(self, mock_cache):
        # Arrange
        from user.tests.helpers import create_hub_editor

        mock_cache.get.return_value = {
            "next": None,
            "previous": None,
            "results": [{"id": self.prereg_entry.id, "content_object": {"id": 1}}],
        }
        editor = create_hub_editor("activity_cache_editor", "Activity Cache Hub")[0]
        editor_client = APIClient()
        editor_client.force_authenticate(user=editor)

        # Act
        response = editor_client.get(ACTIVITY_LIST_URL, {"page": 1, "page_size": 20})

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(mock_cache.get.called)
        self.assertFalse(mock_cache.set.called)

    @patch("feed.views.activity_feed_view.cache")
    def test_moderator_disable_cache_skips_cache(self, mock_cache):
        # Arrange
        from user.tests.helpers import create_random_authenticated_user

        mock_cache.get.return_value = {
            "next": None,
            "previous": None,
            "results": [{"id": self.prereg_entry.id, "content_object": {"id": 1}}],
        }
        moderator = create_random_authenticated_user(
            "activity_cache_mod_bypass", moderator=True
        )
        mod_client = APIClient()
        mod_client.force_authenticate(user=moderator)

        # Act
        response = mod_client.get(
            ACTIVITY_LIST_URL,
            {"page": 1, "page_size": 20, "disable_cache": "true"},
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_cache.get.assert_not_called()
        mock_cache.set.assert_not_called()

    @patch("feed.views.activity_feed_view.cache")
    def test_hub_editor_disable_cache_skips_cache(self, mock_cache):
        # Arrange
        from user.tests.helpers import create_hub_editor

        mock_cache.get.return_value = {
            "next": None,
            "previous": None,
            "results": [{"id": self.prereg_entry.id, "content_object": {"id": 1}}],
        }
        editor = create_hub_editor(
            "activity_cache_editor_bypass", "Activity Cache Bypass Hub"
        )[0]
        editor_client = APIClient()
        editor_client.force_authenticate(user=editor)

        # Act
        response = editor_client.get(
            ACTIVITY_LIST_URL,
            {"page": 1, "page_size": 20, "disable_cache": "true"},
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_cache.get.assert_not_called()
        mock_cache.set.assert_not_called()

    @patch("feed.views.activity_feed_view.cache")
    def test_non_mod_disable_cache_still_uses_cache(self, mock_cache):
        # Arrange
        mock_cache.get.return_value = {
            "next": None,
            "previous": None,
            "results": [{"id": self.prereg_entry.id, "content_object": {"id": 1}}],
        }

        # Act
        response = self.client.get(
            ACTIVITY_LIST_URL,
            {"page": 1, "page_size": 20, "disable_cache": "true"},
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(mock_cache.get.called)
        self.assertFalse(mock_cache.set.called)

    @patch("feed.views.activity_feed_view.cache")
    def test_scoped_and_filtered_requests_skip_cache(self, mock_cache):
        # Arrange / Act
        cases = [
            {"scope": "financial", "page": 1, "page_size": 20},
            {"grant_id": 1, "page": 1, "page_size": 20},
            {"document_type": "PREREGISTRATION", "page": 1, "page_size": 20},
            {"comment_type": AUTHOR_UPDATE, "page": 1, "page_size": 20},
            {"comment_type": [AUTHOR_UPDATE, ""], "page": 1, "page_size": 20},
            {"include_hot_score_breakdown": "true", "page": 1, "page_size": 20},
            {"page": 21, "page_size": 20},
            {"page": 1, "page_size": 10},
        ]
        for params in cases:
            mock_cache.reset_mock()
            response = self.client.get(ACTIVITY_LIST_URL, params)

            # Assert
            self.assertEqual(response.status_code, status.HTTP_200_OK, params)
            mock_cache.get.assert_not_called()
            mock_cache.set.assert_not_called()

    @patch("feed.views.activity_feed_view.cache")
    def test_warm_activity_feed_cache_replaces_pages(self, mock_cache):
        # Arrange / Act
        from feed.activity_feed_cache import activity_feed_cache_key
        from feed.cache_segment import FEED_CACHE_MAX_CACHED_PAGE
        from feed.tasks import warm_activity_feed_cache

        warm_activity_feed_cache()

        # Assert — always refresh pages 1–MAX; empty tails reuse the empty payload
        self.assertEqual(mock_cache.set.call_count, FEED_CACHE_MAX_CACHED_PAGE)
        written_keys = [call.args[0] for call in mock_cache.set.call_args_list]
        self.assertEqual(
            written_keys,
            [
                activity_feed_cache_key(page)
                for page in range(1, FEED_CACHE_MAX_CACHED_PAGE + 1)
            ],
        )
        for call in mock_cache.set.call_args_list:
            payload = call.args[1]
            self.assertIn("results", payload)
            self.assertIn("next", payload)
        # Once an empty page appears, all remaining writes must be empty too.
        saw_empty = False
        for call in mock_cache.set.call_args_list:
            results = call.args[1]["results"]
            if saw_empty or not results:
                saw_empty = True
                self.assertEqual(results, [])


class ActivityFeedReviewMetricsTests(ActivityFeedBaseTests):
    """related_work.review_metrics averages the work's assessed peer reviews."""

    def setUp(self):
        super().setUp()
        self.thread = RhCommentThreadModel.objects.create(
            thread_type=PEER_REVIEW,
            content_type=ContentType.objects.get_for_model(ResearchhubPost),
            object_id=self.prereg_post.id,
            created_by=self.user,
        )
        self.first = self._review(score=4)
        self.second = self._review(score=2)
        self._review(score=1, is_assessed=False)
        self._review(score=5, comment_removed=True)
        self._review(score=5, review_removed=True)

    def _review(
        self,
        score,
        is_assessed=True,
        comment_removed=False,
        review_removed=False,
    ):
        comment = RhCommentModel.objects.create(
            comment_content_json={"ops": [{"insert": "review"}]},
            comment_type=PEER_REVIEW,
            created_by=self.user,
            thread=self.thread,
            is_removed=comment_removed,
        )
        return Review.objects.create(
            score=score,
            created_by=self.user,
            content_type=ContentType.objects.get_for_model(RhCommentModel),
            object_id=comment.id,
            unified_document=self.prereg_doc,
            is_assessed=is_assessed,
            is_removed=review_removed,
        )

    def _get_entry(self, entry_id):
        resp = self.client.get(ACTIVITY_LIST_URL)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        entry = next(
            (entry for entry in resp.data["results"] if entry["id"] == entry_id), None
        )
        self.assertIsNotNone(entry, f"Feed entry {entry_id} not found in response")
        return entry

    def _count_feed_queries(self):
        cache.clear()
        with CaptureQueriesContext(connection) as queries:
            resp = self.client.get(ACTIVITY_LIST_URL)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        return len(queries)

    def test_review_metrics_count_only_assessed_live_reviews(self):
        # Act
        entry = self._get_entry(self.prereg_entry.id)

        # Assert — the unassessed and removed reviews are left out.
        self.assertEqual(
            entry["related_work"]["review_metrics"], {"avg": 3.0, "count": 2}
        )

    def test_assessed_reviews_list_reviewers_oldest_first(self):
        # Act
        entry = self._get_entry(self.prereg_entry.id)

        # Assert
        reviews = entry["related_work"]["assessed_reviews"]
        self.assertEqual(
            [review["id"] for review in reviews], [self.first.id, self.second.id]
        )
        self.assertEqual(reviews[0]["score"], 4)
        self.assertTrue(reviews[0]["is_assessed"])
        self.assertEqual(reviews[0]["author"]["id"], self.user.author_profile.id)

    def test_assessed_reviews_stop_at_three_while_the_count_doesnt(self):
        # Arrange
        self._review(score=3)
        self._review(score=5)

        # Act
        entry = self._get_entry(self.prereg_entry.id)

        # Assert
        related_work = entry["related_work"]
        self.assertEqual(len(related_work["assessed_reviews"]), 3)
        self.assertEqual(related_work["review_metrics"], {"avg": 3.5, "count": 4})

    def test_review_without_a_score_counts_but_is_not_averaged_or_listed(self):
        # Arrange
        unscored = self._review(score=None)

        # Act
        entry = self._get_entry(self.prereg_entry.id)

        # Assert — the same numbers get_review_details gives.
        related_work = entry["related_work"]
        self.assertEqual(related_work["review_metrics"], {"avg": 3.0, "count": 3})
        self.assertEqual(self.prereg_doc.get_review_details(), {"avg": 3.0, "count": 3})
        self.assertNotIn(
            unscored.id, [review["id"] for review in related_work["assessed_reviews"]]
        )

    def test_only_unscored_reviews_average_zero_and_list_nobody(self):
        # Arrange
        Review.objects.filter(id__in=[self.first.id, self.second.id]).update(score=None)

        # Act
        entry = self._get_entry(self.prereg_entry.id)

        # Assert
        related_work = entry["related_work"]
        self.assertEqual(related_work["review_metrics"], {"avg": 0, "count": 2})
        self.assertNotIn("assessed_reviews", related_work)

    def test_more_reviewers_add_no_queries(self):
        # Arrange — the first request warms caches the later ones don't repeat.
        self._count_feed_queries()
        before = self._count_feed_queries()
        for index in range(2):
            review = self._review(score=3)
            reviewer = create_random_authenticated_user(f"reviewer_{index}")
            Review.objects.filter(id=review.id).update(created_by=reviewer)

        # Act
        after = self._count_feed_queries()

        # Assert — reviewers and their verification come with the prefetch.
        self.assertEqual(after, before)

    def test_review_fields_left_out_without_assessed_reviews(self):
        # Act
        entry = self._get_entry(self.discussion_entry.id)

        # Assert
        self.assertNotIn("review_metrics", entry["related_work"])
        self.assertNotIn("assessed_reviews", entry["related_work"])

    def test_review_metrics_match_without_the_prefetch(self):
        # Act — serialized straight from the document, as other callers do.
        related_work = RelatedWorkSerializer.serialize(self.prereg_doc)

        # Assert
        self.assertEqual(related_work["review_metrics"], {"avg": 3.0, "count": 2})
        self.assertEqual(self.prereg_doc.get_review_details(), {"avg": 3.0, "count": 2})
        self.assertEqual(len(related_work["assessed_reviews"]), 2)


class ActivityFeedSlimContentTests(ActivityFeedBaseTests):
    """content_object leaves out the copies related_work makes redundant."""

    REVIEWS = [{"id": 7, "score": 4.0, "is_assessed": True, "author": {"id": 1}}]

    def _get_content(self, entry):
        cache.clear()
        resp = self.client.get(ACTIVITY_LIST_URL)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        found = next((e for e in resp.data["results"] if e["id"] == entry.id), None)
        self.assertIsNotNone(found, f"Feed entry {entry.id} not found in response")
        return found["content_object"]

    def test_post_leaves_out_its_review_list(self):
        # Arrange
        stored = {"id": self.prereg_post.id, "title": "P", "reviews": self.REVIEWS}
        self.prereg_entry.content = stored
        self.prereg_entry.save(update_fields=["content"])

        # Act
        content = self._get_content(self.prereg_entry)

        # Assert — and the stored content is left as it was.
        self.assertNotIn("reviews", content)
        self.assertEqual(content["title"], "P")
        self.prereg_entry.refresh_from_db()
        self.assertEqual(self.prereg_entry.content["reviews"], self.REVIEWS)

    def test_reply_serialized_from_the_comment(self):
        # Arrange — a real reply, serialized live by CommentSerializer.
        thread = RhCommentThreadModel.objects.create(
            content_type=ContentType.objects.get_for_model(ResearchhubPost),
            object_id=self.prereg_post.id,
            created_by=self.user,
        )
        parent = RhCommentModel.objects.create(
            comment_content_json={"ops": [{"insert": "parent"}]},
            created_by=self.user,
            thread=thread,
        )
        reply = RhCommentModel.objects.create(
            comment_content_json={"ops": [{"insert": "reply"}]},
            created_by=self.user,
            thread=thread,
            parent=parent,
        )
        entry = _make_feed_entry(
            RhCommentModel, reply.id, self.prereg_doc, user=self.user
        )

        # Act
        content = self._get_content(entry)

        # Assert
        self.assertEqual(content["id"], reply.id)
        self.assertNotIn("reviews", content["post"])
        self.assertEqual(content["post"]["id"], self.prereg_post.id)
        quoted = content["parent_comment"]
        self.assertEqual(set(quoted), set(ACTIVITY_PARENT_COMMENT_FIELDS))
        self.assertEqual(quoted["id"], parent.id)
        self.assertEqual(
            quoted["comment_content_json"], {"ops": [{"insert": "parent"}]}
        )
        self.assertEqual(quoted["author"]["id"], self.user.author_profile.id)
