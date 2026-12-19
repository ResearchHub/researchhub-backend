import re
from decimal import Decimal

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from feed.models import FeedEntry, HiddenFeedEntry
from hub.tests.helpers import create_hub
from paper.tests.helpers import create_paper
from purchase.models import (
    FundingDistribution,
    FundingPool,
    Fundraise,
    Grant,
    GrantApplication,
    Purchase,
)
from purchase.related_models.constants.currency import RSC, USD
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from purchase.related_models.usd_fundraise_contribution_model import (
    UsdFundraiseContribution,
)
from reputation.models import Escrow
from researchhub_access_group.constants import ADMIN, ASSOCIATE_EDITOR
from researchhub_access_group.models import Permission
from researchhub_comment.constants.rh_comment_thread_types import (
    AUTHOR_UPDATE,
    COMMUNITY_REVIEW,
    GENERIC_COMMENT,
    PEER_REVIEW,
)
from researchhub_comment.models import RhCommentModel, RhCommentThreadModel
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import (
    DISCUSSION,
    GRANT,
    PREREGISTRATION,
)
from researchhub_document.related_models.researchhub_post_model import (
    ResearchhubPostAuthor,
)
from researchhub_document.related_models.researchhub_unified_document_model import (
    ResearchhubUnifiedDocument,
)
from review.models import Review
from user.models import Author
from user.related_models.user_model import AI_EXPERT_EMAIL
from user.services.author_profile_summary_service import (
    FUNDER_MIN_GIVEN_USD,
    AuthorProfileSummaryService,
)
from user.tasks import invalidate_author_profile_caches
from user.tests.helpers import create_random_authenticated_user, create_user

AUTHOR_ACTIVITY_URL = reverse("activity_feed-author-activity")
FUNDING_FEED_URL = "/api/funding_feed/"
GRANT_FEED_URL = "/api/grant_feed/"

# A column tested with IN after an OR, as in `a = 1 OR b IN (SELECT ...)`.
# Postgres cannot turn an IN under an OR into a semi-join, so the whole table
# behind it is read.
OR_IN_PATTERN = re.compile(r'\bOR\s+(NOT\s+)?"[^"]+"\."[^"]+"\s+IN\s+\(')


class AuthorProfileSummaryTests(APITestCase):
    def setUp(self):
        RscExchangeRate.objects.create(
            rate=0.5, real_rate=0.5, price_source="COIN_GECKO", target_currency="USD"
        )
        self.user = create_random_authenticated_user("summary_author")
        self.author = self.user.author_profile
        self.other_user = create_random_authenticated_user("summary_other")

    # Helpers

    def _get_summary(self, author=None):
        author = author or self.author
        response = self.client.get(f"/api/author/{author.id}/profile_summary/")
        self.assertEqual(response.status_code, 200)
        return response.data

    def _get_funding_given(self, author=None, **params):
        author = author or self.author
        response = self.client.get(
            f"/api/author/{author.id}/funding_given/", params or None
        )
        self.assertEqual(response.status_code, 200)
        return response.data

    def _proposal(self, created_by=None, credited=(), **document_fields):
        post = create_post(created_by=created_by, document_type=PREREGISTRATION)
        for position, author in enumerate(credited, start=1):
            ResearchhubPostAuthor.objects.create(
                researchhub_post=post, author=author, position=position
            )
        if document_fields:
            ResearchhubUnifiedDocument.all_objects.filter(
                id=post.unified_document_id
            ).update(**document_fields)
        return post

    def _fundraise(self, post, rsc_holding=0, rsc_paid=0, status=Fundraise.OPEN):
        fundraise = Fundraise.objects.create(
            created_by=post.created_by or self.other_user,
            unified_document=post.unified_document,
            goal_amount=Decimal(1000),
            goal_currency=USD,
            status=status,
        )
        if rsc_holding or rsc_paid:
            fundraise.escrow = Escrow.objects.create(
                created_by=fundraise.created_by,
                hold_type=Escrow.FUNDRAISE,
                content_type=ContentType.objects.get_for_model(Fundraise),
                object_id=fundraise.id,
                amount_holding=Decimal(rsc_holding),
                amount_paid=Decimal(rsc_paid),
            )
            fundraise.save(update_fields=["escrow"])
        return fundraise

    def _rsc_gift(
        self, user, fundraise, amount, paid_status=Purchase.PAID, rsc_usd_rate=None
    ):
        return Purchase.objects.create(
            user=user,
            content_type=ContentType.objects.get_for_model(Fundraise),
            object_id=fundraise.id,
            purchase_method=Purchase.OFF_CHAIN,
            purchase_type=Purchase.FUNDRAISE_CONTRIBUTION,
            paid_status=paid_status,
            amount=str(amount),
            rsc_usd_rate=rsc_usd_rate,
        )

    def _usd_gift(self, user, fundraise, cents, is_refunded=False):
        return UsdFundraiseContribution.objects.create(
            user=user,
            fundraise=fundraise,
            amount_cents=cents,
            fee_cents=0,
            origin_fund_id="test-fund",
            destination_org_id="test-org",
            is_refunded=is_refunded,
        )

    def _rfp(
        self,
        created_by=None,
        amount=1000,
        currency=USD,
        status=Grant.OPEN,
        **document_fields,
    ):
        created_by = created_by or self.other_user
        post = create_post(created_by=created_by, document_type=GRANT)
        grant = Grant.objects.create(
            created_by=created_by,
            unified_document=post.unified_document,
            amount=amount,
            currency=currency,
            organization="Org",
            description="desc",
            status=status,
        )
        if document_fields:
            ResearchhubUnifiedDocument.all_objects.filter(
                id=post.unified_document_id
            ).update(**document_fields)
        return grant

    def _pool(self, created_by=None):
        grant = self._rfp(created_by=created_by)
        return FundingPool.objects.create(grant=grant, created_by=grant.created_by)

    def _usd_pool_gift(self, user, pool, cents, is_refunded=False):
        return UsdFundraiseContribution.objects.create(
            user=user,
            funding_pool=pool,
            amount_cents=cents,
            fee_cents=0,
            origin_fund_id="test-fund",
            destination_org_id="test-org",
            is_refunded=is_refunded,
        )

    def _allocation(self, pool_gift, fundraise, cents):
        """Part of a USD pool gift that an RFP creator allocated to a proposal."""
        return UsdFundraiseContribution.objects.create(
            user=pool_gift.user,
            fundraise=fundraise,
            source_contribution=pool_gift,
            distributed_by=self.other_user,
            amount_cents=cents,
            fee_cents=0,
            origin_fund_id="test-fund",
            destination_org_id="test-org",
        )

    def _pool_gift(self, user, pool, amount):
        return Purchase.objects.create(
            user=user,
            content_type=ContentType.objects.get_for_model(FundingPool),
            object_id=pool.id,
            purchase_method=Purchase.OFF_CHAIN,
            purchase_type=Purchase.FUNDING_POOL_CONTRIBUTION,
            paid_status=Purchase.PAID,
            amount=str(amount),
        )

    def _review(
        self,
        document,
        created_by,
        comment_type=COMMUNITY_REVIEW,
        score=8,
        thread=None,
        parent=None,
        is_assessed=False,
    ):
        thread = thread or RhCommentThreadModel.objects.create(
            content_object=document,
            thread_type=comment_type,
            created_by=created_by,
            updated_by=created_by,
        )
        comment = RhCommentModel.objects.create(
            comment_content_json={"text": "A review."},
            comment_type=comment_type,
            thread=thread,
            parent=parent,
            created_by=created_by,
            updated_by=created_by,
        )
        if score is not None:
            Review.objects.create(
                score=score,
                created_by=created_by,
                content_type=ContentType.objects.get_for_model(RhCommentModel),
                object_id=comment.id,
                unified_document=document.unified_document,
                is_assessed=is_assessed,
            )
        return comment

    def _feed_entry(self, item, unified_document, user, authors=()):
        """A feed entry like the publishing signals create for ``item``."""
        entry = FeedEntry.objects.create(
            content_type=ContentType.objects.get_for_model(item),
            object_id=item.id,
            unified_document=unified_document,
            user=user,
            action=FeedEntry.PUBLISH,
            action_date=timezone.now(),
            content={},
            metrics={},
        )
        entry.authors.add(*authors)
        return entry

    def _comment(self, document, created_by, comment_type=GENERIC_COMMENT, parent=None):
        """A comment on ``document`` with the feed entry its publishing creates."""
        comment = self._review(
            document,
            created_by,
            comment_type=comment_type,
            score=None,
            thread=parent.thread if parent else None,
            parent=parent,
        )
        self._feed_entry(
            comment,
            document.unified_document,
            created_by,
            [created_by.author_profile],
        )
        return comment

    def _author_activity_count(self, **params):
        response = self.client.get(
            AUTHOR_ACTIVITY_URL,
            {"author_id": self.author.id, "page_size": 100, **params},
        )
        self.assertEqual(response.status_code, 200)
        return len(response.data["results"])

    def _summary_sql(self):
        with CaptureQueriesContext(connection) as queries:
            AuthorProfileSummaryService().get_summary(self.author)
        return [query["sql"] for query in queries.captured_queries]

    # Proposals

    def test_proposals_count_counts_public_proposals_the_user_published(self):
        # Arrange
        self._proposal(created_by=self.user)
        self._proposal(created_by=self.user, credited=[self.other_user.author_profile])
        self._proposal(created_by=self.other_user, credited=[self.author])
        self._proposal(created_by=self.user, is_public=False)
        self._proposal(created_by=self.user, status=ResearchhubUnifiedDocument.PENDING)
        self._proposal(created_by=self.user, is_removed=True)
        create_post(created_by=self.user, document_type=DISCUSSION)

        # Act
        summary = self._get_summary()

        # Assert
        self.assertEqual(summary["proposals_count"], 2)

    def test_proposals_count_matches_the_funding_feed_for_the_user(self):
        # Arrange
        self._proposal(created_by=self.user)
        self._proposal(created_by=self.user, credited=[self.other_user.author_profile])
        self._proposal(created_by=self.other_user, credited=[self.author])
        self._proposal(created_by=self.user, is_public=False)
        self._proposal(created_by=self.user, status=ResearchhubUnifiedDocument.PENDING)
        self._proposal(created_by=self.user, is_removed=True)

        # Act
        summary = self._get_summary()
        listed = self.client.get(
            FUNDING_FEED_URL, {"created_by": self.user.id, "page_size": 100}
        )

        # Assert
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(len(listed.data["results"]), summary["proposals_count"])

    # RFPs

    def test_rfps_count_and_budget_cover_the_rfps_the_user_posted(self):
        # Arrange
        self._rfp(created_by=self.user, amount=50000, status=Grant.OPEN)
        self._rfp(created_by=self.user, amount=10000, status=Grant.CLOSED)
        self._rfp(
            created_by=self.user, amount=200, currency=RSC, status=Grant.COMPLETED
        )
        self._rfp(created_by=self.user, amount=999, status=Grant.PENDING)
        self._rfp(created_by=self.user, amount=999, status=Grant.DECLINED)
        self._rfp(created_by=self.user, amount=999, is_removed=True)
        self._rfp(created_by=self.other_user, amount=999)

        # Act
        summary = self._get_summary()

        # Assert
        self.assertEqual(summary["rfps_count"], 3)
        # $60,000 plus 200 RSC at $0.50.
        self.assertEqual(summary["rfp_budget"], {"usd": 60100.0, "rsc": 120200.0})

    def test_rfps_count_matches_the_grant_feed_for_the_user(self):
        # Arrange
        self._rfp(created_by=self.user, status=Grant.OPEN)
        self._rfp(created_by=self.user, status=Grant.CLOSED)
        self._rfp(created_by=self.user, status=Grant.PENDING)
        self._rfp(created_by=self.user, is_removed=True)

        # Act
        summary = self._get_summary()
        listed = self.client.get(
            GRANT_FEED_URL, {"created_by": self.user.id, "page_size": 100}
        )

        # Assert
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(len(listed.data["results"]), summary["rfps_count"])

    def test_private_rfps_are_left_out_like_the_grant_feed(self):
        # Arrange
        self._rfp(created_by=self.user, amount=50000, is_public=False)

        # Act
        summary = self._get_summary()
        listed = self.client.get(GRANT_FEED_URL, {"created_by": self.user.id})

        # Assert
        self.assertEqual(summary["rfps_count"], 0)
        self.assertEqual(summary["rfp_budget"], {"usd": 0.0, "rsc": 0.0})
        self.assertFalse(summary["roles"]["is_funder"])
        self.assertEqual(len(listed.data["results"]), 0)

    # Raised

    def test_raised_sums_amount_raised_over_the_authors_proposal_fundraises(self):
        # Arrange
        proposal_a = self._proposal(created_by=self.user)
        fundraise_a = self._fundraise(proposal_a, rsc_holding=100, rsc_paid=50)
        self._usd_gift(self.other_user, fundraise_a, 2000)
        self._usd_gift(self.other_user, fundraise_a, 9900, is_refunded=True)
        proposal_b = self._proposal(created_by=self.user)
        fundraise_b = self._fundraise(proposal_b)
        self._usd_gift(self.other_user, fundraise_b, 1000)
        self._proposal(created_by=self.user)
        someone_elses = self._proposal(created_by=self.other_user)
        self._fundraise(someone_elses, rsc_holding=500)

        # Act
        summary = self._get_summary()

        # Assert
        # 150 RSC at $0.50 plus $30 in USD contributions.
        self.assertEqual(summary["raised"], {"usd": 105.0, "rsc": 210.0})
        self.assertAlmostEqual(
            summary["raised"]["usd"],
            fundraise_a.get_amount_raised(USD) + fundraise_b.get_amount_raised(USD),
        )
        self.assertEqual(summary["raised_proposals_count"], 2)
        self.assertEqual(summary["proposals_count"], 3)

    def test_raised_proposals_count_only_counts_proposals_that_received_funding(self):
        # Arrange
        rsc_funded = self._fundraise(
            self._proposal(created_by=self.user), rsc_holding=100
        )
        usd_funded = self._fundraise(self._proposal(created_by=self.user))
        self._usd_gift(self.other_user, usd_funded, 1000)
        self._fundraise(self._proposal(created_by=self.user))
        # Closing refunds everything: the escrow is emptied and USD is refunded.
        closed = self._fundraise(
            self._proposal(created_by=self.user), status=Fundraise.CLOSED
        )
        self._usd_gift(self.other_user, closed, 5000, is_refunded=True)
        removed = self._proposal(created_by=self.user, is_removed=True)
        self._fundraise(removed, rsc_holding=500)

        # Act
        summary = self._get_summary()

        # Assert
        self.assertTrue(rsc_funded.has_received_funding())
        self.assertTrue(usd_funded.has_received_funding())
        self.assertFalse(closed.has_received_funding())
        self.assertEqual(summary["proposals_count"], 4)
        self.assertEqual(summary["raised_proposals_count"], 2)
        # 100 RSC at $0.50 plus $10; the removed proposal's 500 RSC is left out.
        self.assertEqual(summary["raised"], {"usd": 60.0, "rsc": 120.0})

    # Peer reviews

    def test_peer_reviews_count_counts_scored_reviews_on_public_proposals(self):
        # Arrange
        proposal = self._proposal(created_by=self.other_user)
        self._review(proposal, self.user)
        self._review(proposal, self.user, comment_type=PEER_REVIEW)
        self._review(proposal, self.user, score=None)
        self._review(proposal, self.user, comment_type=GENERIC_COMMENT)
        self._review(proposal, self.other_user)
        removed_comment = self._review(proposal, self.user)
        RhCommentModel.all_objects.filter(id=removed_comment.id).update(is_removed=True)
        removed_score = self._review(proposal, self.user)
        Review.all_objects.filter(object_id=removed_score.id).update(is_removed=True)
        private_proposal = self._proposal(created_by=self.other_user, is_public=False)
        self._review(private_proposal, self.user)
        self._review(create_paper(), self.user)

        # Act
        summary = self._get_summary()

        # Assert
        self.assertEqual(summary["peer_reviews_count"], 2)

    def test_peer_reviews_count_leaves_out_private_threads_and_orphaned_reviews(self):
        # Arrange
        proposal = self._proposal(created_by=self.other_user)
        self._review(proposal, self.user)
        private = self._review(proposal, self.user)
        Permission.objects.create(
            access_type=ADMIN, source=private.thread, user=self.user
        )
        parent = self._review(proposal, self.other_user)
        self._review(proposal, self.user, thread=parent.thread, parent=parent)
        RhCommentModel.all_objects.filter(id=parent.id).update(is_removed=True)

        # Act
        summary = self._get_summary()

        # Assert
        self.assertEqual(summary["peer_reviews_count"], 1)

    def test_peer_reviews_count_is_the_reviews_list_without_unscored_reviews(self):
        # Arrange
        proposal = self._proposal(created_by=self.other_user)
        scored = [
            self._review(proposal, self.user),
            self._review(proposal, self.user, comment_type=PEER_REVIEW),
        ]
        unscored = self._review(proposal, self.user, score=None)
        for comment in [*scored, unscored]:
            self._feed_entry(
                comment, proposal.unified_document, self.user, [self.author]
            )

        # Act
        summary = self._get_summary()
        listed = self._author_activity_count(scope="peer_reviews")

        # Assert
        # The contract counts only reviews that carry a score; the list also
        # shows unscored review comments.
        self.assertEqual(summary["peer_reviews_count"], 2)
        self.assertEqual(listed, summary["peer_reviews_count"] + 1)

    def test_peer_reviews_count_hides_the_ai_expert_like_the_feed(self):
        # Arrange
        ai_expert = create_user(email=AI_EXPERT_EMAIL)
        self._review(self._proposal(created_by=self.other_user), ai_expert)

        # Act
        summary = self._get_summary(ai_expert.author_profile)

        # Assert
        self.assertEqual(summary["peer_reviews_count"], 0)

    def test_assessed_peer_reviews_count_counts_reviews_the_foundation_assessed(self):
        # Arrange
        proposal = self._proposal(created_by=self.other_user)
        self._review(proposal, self.user, is_assessed=True)
        self._review(proposal, self.user, comment_type=PEER_REVIEW, is_assessed=True)
        self._review(proposal, self.user)
        removed_score = self._review(proposal, self.user, is_assessed=True)
        Review.all_objects.filter(object_id=removed_score.id).update(is_removed=True)
        private_proposal = self._proposal(created_by=self.other_user, is_public=False)
        self._review(private_proposal, self.user, is_assessed=True)
        self._review(proposal, self.other_user, is_assessed=True)

        # Act
        summary = self._get_summary()

        # Assert
        self.assertEqual(summary["peer_reviews_count"], 3)
        self.assertEqual(summary["assessed_peer_reviews_count"], 2)

    def test_peer_reviewer_role_needs_more_than_two_assessed_reviews(self):
        # Arrange
        proposal = self._proposal(created_by=self.other_user)
        for _ in range(2):
            self._review(proposal, self.user, is_assessed=True)
        self._review(proposal, self.user)
        before = self._get_summary()["roles"]["is_peer_reviewer"]
        invalidate_author_profile_caches(None, self.author.id)
        self._review(proposal, self.user, is_assessed=True)

        # Act
        after = self._get_summary()["roles"]["is_peer_reviewer"]

        # Assert
        self.assertFalse(before)
        self.assertTrue(after)

    # Comments

    def test_comments_count_matches_the_comments_list(self):
        # Arrange
        proposal = self._proposal(created_by=self.other_user)
        own_proposal = self._proposal(created_by=self.user)
        rfp = self._rfp(created_by=self.other_user)
        theirs = self._comment(proposal, self.other_user)
        self._comment(proposal, self.user)
        self._comment(proposal, self.user, parent=theirs)
        self._comment(own_proposal, self.user, comment_type=AUTHOR_UPDATE)
        uncredited = self._review(
            rfp, self.user, comment_type=GENERIC_COMMENT, score=None
        )
        self._feed_entry(uncredited, rfp.unified_document, self.user)
        review = self._review(proposal, self.user)
        self._feed_entry(review, proposal.unified_document, self.user, [self.author])

        # Act
        summary = self._get_summary()
        listed = self._author_activity_count(scope="comments")

        # Assert
        self.assertEqual(summary["comments_count"], 4)
        self.assertEqual(listed, summary["comments_count"])
        self.assertEqual(self._author_activity_count(scope="peer_reviews"), 1)

    def test_comments_count_leaves_out_what_the_feed_hides(self):
        # Arrange
        proposal = self._proposal(created_by=self.other_user)
        removed_proposal = self._proposal(created_by=self.other_user, is_removed=True)
        paper = create_paper()
        self._comment(proposal, self.user)
        removed = self._comment(proposal, self.user)
        RhCommentModel.all_objects.filter(id=removed.id).update(is_removed=True)
        removed_parent = self._comment(proposal, self.other_user)
        self._comment(proposal, self.user, parent=removed_parent)
        RhCommentModel.all_objects.filter(id=removed_parent.id).update(is_removed=True)
        hidden = self._comment(proposal, self.user)
        HiddenFeedEntry.objects.create(
            feed_entry=FeedEntry.objects.get(object_id=hidden.id),
            hidden_by=self.other_user,
        )
        self._comment(removed_proposal, self.user)
        on_paper = self._review(
            paper, self.user, comment_type=GENERIC_COMMENT, score=None
        )
        self._feed_entry(on_paper, paper.unified_document, self.user, [self.author])

        # Act
        summary = self._get_summary()
        listed = self._author_activity_count(scope="comments")

        # Assert
        self.assertEqual(summary["comments_count"], 1)
        self.assertEqual(listed, 1)

    def test_comments_count_hides_the_ai_expert_like_the_feed(self):
        # Arrange
        ai_expert = create_user(email=AI_EXPERT_EMAIL)
        self._comment(self._proposal(created_by=self.other_user), ai_expert)

        # Act
        summary = self._get_summary(ai_expert.author_profile)

        # Assert
        self.assertEqual(summary["comments_count"], 0)

    # Gifts

    def test_gifts_cover_rsc_usd_and_funding_pool_contributions(self):
        # Arrange
        proposal = self._proposal(created_by=self.other_user)
        fundraise = self._fundraise(proposal)
        self._rsc_gift(self.user, fundraise, 100)
        self._rsc_gift(self.user, fundraise, 20)
        self._rsc_gift(self.user, fundraise, 999, paid_status=Purchase.FAILED)
        self._usd_gift(self.user, fundraise, 3000)
        self._usd_gift(self.user, fundraise, 5000, is_refunded=True)
        second_fundraise = self._fundraise(self._proposal(created_by=self.other_user))
        self._usd_gift(self.user, second_fundraise, 1000)
        pool = self._pool()
        self._pool_gift(self.user, pool, 40)
        self._rsc_gift(self.other_user, fundraise, 70)

        # Pool money the user distributed to a proposal is the pool
        # contributors' gift, not the user's.
        distributed_to = self._proposal(created_by=self.other_user)
        distributed_fundraise = self._fundraise(distributed_to)
        FundingDistribution.objects.create(
            pool=pool,
            distributed_by=self.user,
            amount=Decimal(500),
            application=GrantApplication.objects.create(
                grant=pool.grant,
                preregistration_post=distributed_to,
                applicant=self.other_user,
            ),
            target_fundraise=distributed_fundraise,
            fundraise_purchase=self._rsc_gift(self.user, distributed_fundraise, 500),
        )

        # Act
        summary = self._get_summary()

        # Assert
        self.assertEqual(summary["gifts_count"], 5)
        # 160 RSC at $0.50 plus $40 in USD contributions.
        self.assertEqual(summary["given"], {"usd": 120.0, "rsc": 240.0})
        # The two proposals and the pool's RFP.
        self.assertEqual(summary["funded_count"], 3)

    def test_given_values_rsc_at_the_rate_of_each_gift(self):
        # Arrange
        fundraise = self._fundraise(self._proposal(created_by=self.other_user))
        self._rsc_gift(self.user, fundraise, 100, rsc_usd_rate=1.0)
        # Legacy gifts without a stored rate fall back to the latest ($0.50).
        self._rsc_gift(self.user, fundraise, 20)
        self._usd_gift(self.user, fundraise, 1000)

        # Act
        summary = self._get_summary()

        # Assert
        # $100 + $10 for the RSC, plus $10; RSC is 120 plus $10 at $0.50.
        self.assertEqual(summary["given"], {"usd": 120.0, "rsc": 140.0})

    def test_gifts_to_closed_fundraises_are_left_out_as_refunded(self):
        # Arrange
        # close_fundraise refunds every RSC contribution through the escrow
        # without marking the purchase, then sets the status to CLOSED.
        closed = self._fundraise(
            self._proposal(created_by=self.other_user), status=Fundraise.CLOSED
        )
        self._rsc_gift(self.user, closed, 100)
        reopened_elsewhere = self._fundraise(self._proposal(created_by=self.other_user))
        self._rsc_gift(self.user, reopened_elsewhere, 100)
        completed = self._fundraise(
            self._proposal(created_by=self.other_user), status=Fundraise.COMPLETED
        )
        self._rsc_gift(self.user, completed, 40)

        # Act
        summary = self._get_summary()

        # Assert
        self.assertEqual(summary["gifts_count"], 2)
        self.assertEqual(summary["given"], {"usd": 70.0, "rsc": 140.0})
        self.assertEqual(summary["funded_count"], 2)

    def test_usd_only_funder_counts_gifts_and_projects(self):
        # Arrange
        first = self._fundraise(self._proposal(created_by=self.other_user))
        second = self._fundraise(self._proposal(created_by=self.other_user))
        self._usd_gift(self.user, first, 25000)
        self._usd_gift(self.user, second, 25000)
        self._usd_gift(self.user, second, 1000, is_refunded=True)

        # Act
        summary = self._get_summary()

        # Assert
        self.assertEqual(summary["gifts_count"], 2)
        self.assertEqual(summary["funded_count"], 2)
        self.assertEqual(summary["given"], {"usd": 500.0, "rsc": 1000.0})

    def test_usd_pool_gift_counts_once_and_not_again_for_its_allocations(self):
        # Arrange
        pool = self._pool()
        pool_gift = self._usd_pool_gift(self.user, pool, 100000)
        first = self._fundraise(self._proposal(created_by=self.other_user))
        second = self._fundraise(self._proposal(created_by=self.other_user))
        self._allocation(pool_gift, first, 60000)
        self._allocation(pool_gift, second, 40000)
        self._usd_pool_gift(self.user, pool, 5000, is_refunded=True)

        # Act
        summary = self._get_summary()

        # Assert
        self.assertEqual(summary["given"], {"usd": 1000.0, "rsc": 2000.0})
        self.assertEqual(summary["gifts_count"], 1)
        self.assertEqual(summary["funded_count"], 1)

    def test_gifts_to_removed_documents_are_left_out(self):
        # Arrange
        removed = self._fundraise(
            self._proposal(created_by=self.other_user, is_removed=True)
        )
        self._rsc_gift(self.user, removed, 100)
        self._usd_gift(self.user, removed, 1000)
        removed_pool = self._pool()
        ResearchhubUnifiedDocument.all_objects.filter(
            id=removed_pool.grant.unified_document_id
        ).update(is_removed=True)
        self._pool_gift(self.user, removed_pool, 40)

        # Act
        summary = self._get_summary()

        # Assert
        self.assertEqual(summary["gifts_count"], 0)
        self.assertEqual(summary["funded_count"], 0)
        self.assertEqual(summary["given"], {"usd": 0.0, "rsc": 0.0})

    def test_gifts_to_works_visitors_cannot_see_are_left_out(self):
        # Arrange
        private = self._fundraise(
            self._proposal(created_by=self.other_user, is_public=False)
        )
        self._rsc_gift(self.user, private, 100)
        self._usd_gift(self.user, private, 1000)
        private_pool = self._pool()
        ResearchhubUnifiedDocument.all_objects.filter(
            id=private_pool.grant.unified_document_id
        ).update(is_public=False)
        self._pool_gift(self.user, private_pool, 40)
        self._usd_pool_gift(self.user, private_pool, 5000)

        # Act
        summary = self._get_summary()
        rows = self._get_funding_given()

        # Assert
        self.assertEqual(summary["gifts_count"], 0)
        self.assertEqual(summary["funded_count"], 0)
        self.assertEqual(summary["given"], {"usd": 0.0, "rsc": 0.0})
        self.assertEqual(rows["count"], 0)

    # Roles

    def test_funder_role_needs_the_minimum_given(self):
        # Arrange
        fundraise = self._fundraise(self._proposal(created_by=self.other_user))
        self._usd_gift(self.user, fundraise, FUNDER_MIN_GIVEN_USD * 100 - 1)
        just_below = self._get_summary()["roles"]["is_funder"]
        invalidate_author_profile_caches(None, self.author.id)
        self._usd_gift(self.user, fundraise, 1)

        # Act
        at_minimum = self._get_summary()["roles"]["is_funder"]

        # Assert
        self.assertFalse(just_below)
        self.assertTrue(at_minimum)

    def test_funder_role_comes_with_a_listed_rfp(self):
        # Arrange
        self._rfp(created_by=self.user, status=Grant.PENDING)
        pending_only = self._get_summary()["roles"]["is_funder"]
        invalidate_author_profile_caches(None, self.author.id)
        self._rfp(created_by=self.user, status=Grant.CLOSED)

        # Act
        with_rfp = self._get_summary()["roles"]["is_funder"]

        # Assert
        self.assertFalse(pending_only)
        self.assertTrue(with_rfp)

    def test_editor_role_is_hub_editorship(self):
        # Arrange
        before = self._get_summary()["roles"]["is_editor"]
        invalidate_author_profile_caches(None, self.author.id)
        Permission.objects.create(
            access_type=ASSOCIATE_EDITOR, source=create_hub("Biology"), user=self.user
        )

        # Act
        after = self._get_summary()["roles"]["is_editor"]

        # Assert
        self.assertFalse(before)
        self.assertTrue(after)

    # Users the feed hides, and authors without a user

    # Keeping what they gave private

    def _hide_funding_given(self):
        Author.objects.filter(id=self.author.id).update(is_funding_given_public=False)

    def _give(self, cents=FUNDER_MIN_GIVEN_USD * 100):
        fundraise = self._fundraise(self._proposal(created_by=self.other_user))
        self._usd_gift(self.user, fundraise, cents)

    def test_summary_says_whether_funding_given_is_public(self):
        # Act
        shown = self._get_summary()
        self._hide_funding_given()
        hidden = self._get_summary()

        # Assert
        self.assertTrue(shown["is_funding_given_public"])
        self.assertFalse(hidden["is_funding_given_public"])

    def test_visitors_do_not_see_what_a_private_giver_gave(self):
        # Arrange
        self._give()
        self._proposal(created_by=self.user)
        self._hide_funding_given()

        # Act
        anonymous = self._get_summary()
        self.client.force_authenticate(self.other_user)
        signed_in = self._get_summary()

        # Assert
        for summary in (anonymous, signed_in):
            self.assertIsNone(summary["given"])
            self.assertIsNone(summary["funded_count"])
            self.assertIsNone(summary["gifts_count"])
            self.assertFalse(summary["roles"]["is_funder"])
            self.assertEqual(summary["proposals_count"], 1)

    def test_private_giver_stays_a_funder_for_posting_an_rfp(self):
        # Arrange
        self._give()
        self._rfp(created_by=self.user)
        self._hide_funding_given()

        # Act
        summary = self._get_summary()

        # Assert
        self.assertTrue(summary["roles"]["is_funder"])
        self.assertIsNone(summary["given"])

    def test_private_giver_still_sees_what_they_gave(self):
        # Arrange
        self._give(cents=250000)
        self._hide_funding_given()
        self.client.force_authenticate(self.user)

        # Act
        summary = self._get_summary()
        rows = self._get_funding_given()

        # Assert
        self.assertFalse(summary["is_funding_given_public"])
        self.assertEqual(summary["given"]["usd"], 2500.0)
        self.assertEqual(summary["funded_count"], 1)
        self.assertTrue(summary["roles"]["is_funder"])
        self.assertEqual(rows["count"], 1)

    def test_funding_given_is_forbidden_to_others_when_private(self):
        # Arrange
        self._give()
        self._hide_funding_given()
        url = f"/api/author/{self.author.id}/funding_given/"

        # Act
        anonymous = self.client.get(url)
        self.client.force_authenticate(self.other_user)
        signed_in = self.client.get(url)

        # Assert
        self.assertEqual(anonymous.status_code, 403)
        self.assertEqual(signed_in.status_code, 403)

    def test_hiding_takes_effect_over_a_warm_cache(self):
        # Arrange
        self._give()
        warm = self._get_summary()
        self._get_funding_given()
        self._hide_funding_given()

        # Act
        summary = self._get_summary()
        listed = self.client.get(f"/api/author/{self.author.id}/funding_given/")

        # Assert
        self.assertEqual(warm["funded_count"], 1)
        self.assertIsNone(summary["funded_count"])
        self.assertEqual(listed.status_code, 403)

    def test_only_the_author_can_change_whether_funding_given_is_public(self):
        # Arrange
        url = f"/api/author/{self.author.id}/"

        # Act
        self.client.force_authenticate(self.other_user)
        by_other = self.client.patch(url, {"is_funding_given_public": False})
        self.client.force_authenticate(self.user)
        by_author = self.client.patch(url, {"is_funding_given_public": False})

        # Assert
        self.assertEqual(by_other.status_code, 403)
        self.assertEqual(by_author.status_code, 200)
        self.author.refresh_from_db()
        self.assertFalse(self.author.is_funding_given_public)

    def test_inactive_user_gets_zero_figures(self):
        # Arrange
        self._proposal(created_by=self.user)
        self._rfp(created_by=self.user)
        proposal = self._proposal(created_by=self.other_user)
        self._review(proposal, self.user)
        self._rsc_gift(self.user, self._fundraise(proposal), 100)
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])

        # Act
        summary = self._get_summary()
        funding_given = self._get_funding_given()

        # Assert
        self.assertEqual(summary["proposals_count"], 0)
        self.assertEqual(summary["rfps_count"], 0)
        self.assertEqual(summary["peer_reviews_count"], 0)
        self.assertEqual(summary["gifts_count"], 0)
        self.assertEqual(summary["funded_count"], 0)
        self.assertEqual(summary["given"], {"usd": 0.0, "rsc": 0.0})
        self.assertEqual(funding_given["count"], 0)

    def test_author_without_user_gets_zero_figures(self):
        # Arrange
        author = Author.objects.create(first_name="Ada", last_name="Lovelace")
        proposal = self._proposal(created_by=self.other_user, credited=[author])
        self._fundraise(proposal, rsc_holding=10)

        # Act
        summary = self._get_summary(author)

        # Assert
        self.assertEqual(
            summary,
            {
                "proposals_count": 0,
                "raised": {"usd": 0.0, "rsc": 0.0},
                "raised_proposals_count": 0,
                "rfps_count": 0,
                "rfp_budget": {"usd": 0.0, "rsc": 0.0},
                "peer_reviews_count": 0,
                "assessed_peer_reviews_count": 0,
                "comments_count": 0,
                "funded_count": 0,
                "gifts_count": 0,
                "given": {"usd": 0.0, "rsc": 0.0},
                "roles": {
                    "is_funder": False,
                    "is_editor": False,
                    "is_peer_reviewer": False,
                },
                "is_funding_given_public": True,
            },
        )

    # Request handling

    def test_unknown_author_returns_404(self):
        # Act
        response = self.client.get("/api/author/999999999/profile_summary/")

        # Assert
        self.assertEqual(response.status_code, 404)

    def test_soft_deleted_author_returns_404(self):
        # Arrange
        Author.all_objects.filter(id=self.author.id).update(is_removed=True)

        # Act
        response = self.client.get(f"/api/author/{self.author.id}/profile_summary/")

        # Assert
        self.assertEqual(response.status_code, 404)

    def test_post_is_not_allowed(self):
        # Act
        response = self.client.post(f"/api/author/{self.author.id}/profile_summary/")

        # Assert
        self.assertEqual(response.status_code, 405)

    def test_summary_is_cached_until_author_caches_are_invalidated(self):
        # Arrange
        first = self._get_summary()
        self._proposal(created_by=self.user)

        # Act
        cached = self._get_summary()
        invalidate_author_profile_caches(None, self.author.id)
        refreshed = self._get_summary()

        # Assert
        self.assertEqual(first["proposals_count"], 0)
        self.assertEqual(cached["proposals_count"], 0)
        self.assertEqual(refreshed["proposals_count"], 1)

    def test_own_profile_gets_fresh_figures_and_refreshes_the_cache(self):
        # Arrange
        self._get_summary()
        self._proposal(created_by=self.user)
        cached = self._get_summary()

        # Act
        self.client.force_authenticate(self.user)
        own = self._get_summary()
        self.client.force_authenticate(None)
        after = self._get_summary()

        # Assert
        self.assertEqual(cached["proposals_count"], 0)
        self.assertEqual(own["proposals_count"], 1)
        self.assertEqual(after["proposals_count"], 1)

    # Query shape

    def test_queries_start_from_the_authors_rows(self):
        # Arrange
        proposal = self._proposal(created_by=self.user)
        self._rfp(created_by=self.user)
        fundraise = self._fundraise(proposal, rsc_holding=10)
        self._rsc_gift(self.user, fundraise, 5)
        self._usd_gift(self.user, fundraise, 100)
        self._pool_gift(self.user, self._pool(), 5)
        self._review(self._proposal(created_by=self.other_user), self.user)
        self._comment(self._proposal(created_by=self.other_user), self.user)

        # Act
        statements = self._summary_sql()

        # Assert
        offending = [sql for sql in statements if OR_IN_PATTERN.search(sql)]
        self.assertEqual(offending, [])
        self.assertTrue(
            OR_IN_PATTERN.search('WHERE ("a"."b" = 1 OR "a"."b" IN (SELECT 1))')
        )

    def test_query_count_does_not_grow_with_activity(self):
        # Arrange
        service = AuthorProfileSummaryService()
        pool = self._pool()

        def add_activity():
            proposal = self._proposal(created_by=self.user)
            fundraise = self._fundraise(proposal, rsc_holding=10)
            self._usd_gift(self.other_user, fundraise, 100)
            self._rfp(created_by=self.user)
            self._review(self._proposal(created_by=self.other_user), self.user)
            self._comment(self._proposal(created_by=self.other_user), self.user)
            self._rsc_gift(self.user, fundraise, 5)
            self._usd_gift(self.user, fundraise, 100)
            self._pool_gift(self.user, pool, 5)
            self._usd_pool_gift(self.user, self._pool(), 100)

        add_activity()
        # Warm the exchange rate and content type caches so both runs match.
        service.get_summary(self.author)
        with CaptureQueriesContext(connection) as few:
            service.get_summary(self.author)

        for _ in range(4):
            add_activity()

        # Act
        with CaptureQueriesContext(connection) as many:
            summary = service.get_summary(self.author)

        # Assert
        self.assertEqual(summary["proposals_count"], 5)
        self.assertEqual(summary["rfps_count"], 5)
        self.assertEqual(summary["comments_count"], 5)
        self.assertEqual(len(many.captured_queries), len(few.captured_queries))

    # Funding given

    def test_funding_given_lists_one_row_per_work_largest_first(self):
        # Arrange
        small = self._proposal(created_by=self.other_user)
        small_fundraise = self._fundraise(small)
        self._rsc_gift(self.user, small_fundraise, 20)
        large = self._proposal(created_by=self.other_user)
        large_fundraise = self._fundraise(large)
        self._rsc_gift(self.user, large_fundraise, 100)
        self._usd_gift(self.user, large_fundraise, 3000)
        self._usd_gift(self.user, large_fundraise, 5000, is_refunded=True)
        pool = self._pool()
        self._pool_gift(self.user, pool, 40)
        pool_gift = self._usd_pool_gift(self.user, pool, 1000)
        self._allocation(pool_gift, small_fundraise, 1000)
        self._rsc_gift(self.other_user, small_fundraise, 999)

        # Act
        funding_given = self._get_funding_given()
        summary = self._get_summary()

        # Assert
        rows = funding_given["results"]
        self.assertEqual(funding_given["count"], 3)
        self.assertEqual(
            [row["unified_document"]["id"] for row in rows],
            [
                large.unified_document_id,
                pool.grant.unified_document_id,
                small.unified_document_id,
            ],
        )
        self.assertEqual(
            [row["unified_document"]["document_type"] for row in rows],
            [PREREGISTRATION, GRANT, PREREGISTRATION],
        )
        # 100 RSC at $0.50 plus $30.
        self.assertEqual(rows[0]["amount"], {"usd": 80.0, "rsc": 160.0})
        self.assertEqual(rows[0]["contributions_count"], 2)
        self.assertEqual(rows[0]["post_id"], large.id)
        self.assertEqual(rows[0]["unified_document"]["slug"], large.slug)
        # 40 RSC at $0.50 plus the $10 USD pool gift, counted once.
        self.assertEqual(rows[1]["amount"], {"usd": 30.0, "rsc": 60.0})
        self.assertEqual(rows[1]["contributions_count"], 2)
        self.assertEqual(rows[2]["amount"], {"usd": 10.0, "rsc": 20.0})
        self.assertIsNotNone(rows[2]["latest_date"])
        self.assertEqual(
            round(sum(row["amount"]["usd"] for row in rows), 2),
            summary["given"]["usd"],
        )
        self.assertEqual(
            sum(row["contributions_count"] for row in rows), summary["gifts_count"]
        )
        self.assertEqual(len(rows), summary["funded_count"])

    def test_funding_given_is_paginated(self):
        # Arrange
        for amount in (30, 20, 10):
            fundraise = self._fundraise(self._proposal(created_by=self.other_user))
            self._rsc_gift(self.user, fundraise, amount)

        # Act
        first_page = self._get_funding_given(page_size=2)
        second_page = self._get_funding_given(page_size=2, page=2)

        # Assert
        self.assertEqual(first_page["count"], 3)
        self.assertEqual(len(first_page["results"]), 2)
        self.assertIsNotNone(first_page["next"])
        self.assertEqual(len(second_page["results"]), 1)
        self.assertEqual(second_page["results"][0]["amount"]["usd"], 5.0)

    def test_funding_given_is_cached_and_fresh_for_the_author(self):
        # Arrange
        self._get_funding_given()
        fundraise = self._fundraise(self._proposal(created_by=self.other_user))
        self._rsc_gift(self.user, fundraise, 10)

        # Act
        cached = self._get_funding_given()
        self.client.force_authenticate(self.user)
        own = self._get_funding_given()
        self.client.force_authenticate(None)
        invalidate_author_profile_caches(None, self.author.id)
        refreshed = self._get_funding_given()

        # Assert
        self.assertEqual(cached["count"], 0)
        self.assertEqual(own["count"], 1)
        self.assertEqual(refreshed["count"], 1)

    def test_funding_given_for_unknown_author_returns_404(self):
        # Act
        response = self.client.get("/api/author/999999999/funding_given/")

        # Assert
        self.assertEqual(response.status_code, 404)

    def test_funding_given_query_count_does_not_grow_with_gifts(self):
        # Arrange
        service = AuthorProfileSummaryService()

        def add_gifts():
            fundraise = self._fundraise(self._proposal(created_by=self.other_user))
            self._rsc_gift(self.user, fundraise, 5)
            self._usd_gift(self.user, fundraise, 100)
            pool = self._pool()
            self._pool_gift(self.user, pool, 5)
            self._usd_pool_gift(self.user, pool, 100)

        add_gifts()
        service.get_funding_given(self.author)
        with CaptureQueriesContext(connection) as few:
            service.get_funding_given(self.author)

        for _ in range(4):
            add_gifts()

        # Act
        with CaptureQueriesContext(connection) as many:
            rows = service.get_funding_given(self.author)

        # Assert
        self.assertEqual(len(rows), 10)
        self.assertEqual(len(many.captured_queries), len(few.captured_queries))
