from decimal import Decimal

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from hub.models import Hub
from hub.tests.helpers import create_hub
from paper.related_models.authorship_model import Authorship
from paper.tests.helpers import create_paper
from purchase.models import (
    FundingDistribution,
    FundingPool,
    Fundraise,
    Grant,
    GrantApplication,
    Purchase,
)
from purchase.related_models.constants.currency import USD
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from purchase.related_models.usd_fundraise_contribution_model import (
    UsdFundraiseContribution,
)
from reputation.models import Escrow
from researchhub_comment.constants.rh_comment_thread_types import (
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
from user.services.author_profile_summary_service import AuthorProfileSummaryService
from user.tasks import invalidate_author_profile_caches
from user.tests.helpers import create_random_authenticated_user, create_user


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

    def _work(self, author=None, hubs=()):
        paper = create_paper()
        Authorship.objects.create(author=author or self.author, paper=paper)
        paper.unified_document.hubs.add(*hubs)
        return paper

    def _proposal(self, created_by=None, credited=(), hubs=(), **document_fields):
        post = create_post(created_by=created_by, document_type=PREREGISTRATION)
        for position, author in enumerate(credited, start=1):
            ResearchhubPostAuthor.objects.create(
                researchhub_post=post, author=author, position=position
            )
        post.unified_document.hubs.add(*hubs)
        if document_fields:
            ResearchhubUnifiedDocument.all_objects.filter(
                id=post.unified_document_id
            ).update(**document_fields)
        return post

    def _fundraise(self, post, rsc_holding=0, rsc_paid=0):
        fundraise = Fundraise.objects.create(
            created_by=post.created_by or self.other_user,
            unified_document=post.unified_document,
            goal_amount=Decimal(1000),
            goal_currency=USD,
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

    def _rsc_gift(self, user, fundraise, amount, paid_status=Purchase.PAID):
        return Purchase.objects.create(
            user=user,
            content_type=ContentType.objects.get_for_model(Fundraise),
            object_id=fundraise.id,
            purchase_method=Purchase.OFF_CHAIN,
            purchase_type=Purchase.FUNDRAISE_CONTRIBUTION,
            paid_status=paid_status,
            amount=str(amount),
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

    def _pool(self):
        post = create_post(created_by=self.other_user, document_type=GRANT)
        grant = Grant.objects.create(
            created_by=self.other_user,
            unified_document=post.unified_document,
            amount=1000,
            currency=USD,
            organization="Org",
            description="desc",
        )
        return FundingPool.objects.create(grant=grant, created_by=self.other_user)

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

    def _review(self, document, created_by, comment_type=COMMUNITY_REVIEW, score=8):
        thread = RhCommentThreadModel.objects.create(
            content_object=document,
            thread_type=comment_type,
            created_by=created_by,
            updated_by=created_by,
        )
        comment = RhCommentModel.objects.create(
            comment_content_json={"text": "A review."},
            comment_type=comment_type,
            thread=thread,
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
            )
        return comment

    # Tests

    def test_works_count_matches_publications_including_merged_authors(self):
        # Arrange
        self._work()
        self._work()
        merged_author = Author.objects.create(
            first_name="Merged", last_name="Author", merged_with_author=self.author
        )
        self._work(author=merged_author)
        removed_paper = self._work()
        ResearchhubUnifiedDocument.all_objects.filter(
            id=removed_paper.unified_document_id
        ).update(is_removed=True)
        self._work(author=self.other_user.author_profile)

        # Act
        summary = self._get_summary()
        publications = self.client.get(f"/api/author/{self.author.id}/publications/")

        # Assert
        self.assertEqual(summary["works_count"], 3)
        self.assertEqual(publications.data["count"], 3)

    def test_proposals_count_includes_credited_and_uncredited_public_proposals(self):
        # Arrange
        self._proposal(created_by=self.other_user, credited=[self.author])
        self._proposal(created_by=self.user)
        self._proposal(created_by=self.user, credited=[self.other_user.author_profile])
        self._proposal(created_by=self.user, is_public=False)
        self._proposal(created_by=self.user, status=ResearchhubUnifiedDocument.PENDING)
        self._proposal(created_by=self.user, is_removed=True)
        create_post(created_by=self.user, document_type=DISCUSSION)

        # Act
        summary = self._get_summary()

        # Assert
        self.assertEqual(summary["proposals_count"], 2)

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

    def test_peer_reviews_count_hides_the_ai_expert_like_the_feed(self):
        # Arrange
        ai_expert = create_user(email=AI_EXPERT_EMAIL)
        self._review(self._proposal(created_by=self.other_user), ai_expert)

        # Act
        summary = self._get_summary(ai_expert.author_profile)

        # Assert
        self.assertEqual(summary["peer_reviews_count"], 0)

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

    def test_top_hubs_ranks_topic_hubs_across_works_and_proposals(self):
        # Arrange
        biology = create_hub("Biology")
        chemistry = create_hub("Chemistry")
        physics = create_hub("Physics")
        math = create_hub("Math")
        art = create_hub("Art")
        history = create_hub("History")
        journal = create_hub("arXiv", namespace=Hub.Namespace.JOURNAL)
        removed = create_hub("Removed")
        removed.is_removed = True
        removed.save()
        always = (journal, removed)

        self._work(hubs=(biology, chemistry, *always))
        self._work(hubs=(biology, physics, *always))
        self._proposal(
            created_by=self.user, hubs=(biology, chemistry, physics, math, *always)
        )
        self._proposal(created_by=self.user, hubs=(art, history, *always))
        self._work(author=self.other_user.author_profile, hubs=(math,))

        # Act
        summary = self._get_summary()

        # Assert
        self.assertEqual(
            summary["top_hubs"],
            [
                {"id": hub.id, "name": hub.name, "slug": hub.slug}
                for hub in (biology, chemistry, physics, art, history)
            ],
        )

    def test_author_without_user_reports_credited_work_and_zero_user_fields(self):
        # Arrange
        author = Author.objects.create(first_name="Ada", last_name="Lovelace")
        hub = create_hub("Computing")
        self._work(author=author, hubs=(hub,))
        proposal = self._proposal(created_by=self.other_user, credited=[author])
        self._fundraise(proposal, rsc_holding=10)

        # Act
        summary = self._get_summary(author)

        # Assert
        self.assertEqual(
            summary,
            {
                "works_count": 1,
                "proposals_count": 1,
                "peer_reviews_count": 0,
                "funded_count": 0,
                "gifts_count": 0,
                "given": {"usd": 0.0, "rsc": 0.0},
                "raised": {"usd": 5.0, "rsc": 10.0},
                "raised_proposals_count": 1,
                "top_hubs": [{"id": hub.id, "name": hub.name, "slug": hub.slug}],
            },
        )

    def test_unknown_author_returns_404(self):
        # Act
        response = self.client.get("/api/author/999999999/profile_summary/")

        # Assert
        self.assertEqual(response.status_code, 404)

    def test_summary_is_cached_until_author_caches_are_invalidated(self):
        # Arrange
        first = self._get_summary()
        self._work()

        # Act
        cached = self._get_summary()
        invalidate_author_profile_caches(None, self.author.id)
        refreshed = self._get_summary()

        # Assert
        self.assertEqual(first["works_count"], 0)
        self.assertEqual(cached["works_count"], 0)
        self.assertEqual(refreshed["works_count"], 1)

    def test_query_count_does_not_grow_with_activity(self):
        # Arrange
        service = AuthorProfileSummaryService()
        pool = self._pool()

        def add_activity():
            proposal = self._proposal(
                created_by=self.user, hubs=(create_hub(f"Hub {Hub.objects.count()}"),)
            )
            fundraise = self._fundraise(proposal, rsc_holding=10)
            self._usd_gift(self.other_user, fundraise, 100)
            self._work()
            self._review(self._proposal(created_by=self.other_user), self.user)
            self._rsc_gift(self.user, fundraise, 5)
            self._usd_gift(self.user, fundraise, 100)
            self._pool_gift(self.user, pool, 5)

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
        self.assertEqual(len(many.captured_queries), len(few.captured_queries))
