import re
from decimal import Decimal

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from feed.models import FeedEntry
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
from researchhub_access_group.constants import ADMIN
from researchhub_access_group.models import Permission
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

AUTHOR_ACTIVITY_URL = reverse("activity_feed-author-activity")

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

    def _review(
        self,
        document,
        created_by,
        comment_type=COMMUNITY_REVIEW,
        score=8,
        thread=None,
        parent=None,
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

    # Works

    def test_works_count_matches_publications_including_merged_authors(self):
        # Arrange
        self._work()
        self._work()
        merged_author = Author.objects.create(
            first_name="Merged", last_name="Author", merged_with_author=self.author
        )
        self._work(author=merged_author)
        removed_merged_author = Author.objects.create(
            first_name="Removed", last_name="Merged", merged_with_author=self.author
        )
        self._work(author=removed_merged_author)
        Author.all_objects.filter(id=removed_merged_author.id).update(is_removed=True)
        removed_paper = self._work()
        ResearchhubUnifiedDocument.all_objects.filter(
            id=removed_paper.unified_document_id
        ).update(is_removed=True)
        self._work(author=self.other_user.author_profile)

        # Act
        summary = self._get_summary()
        publications = self.client.get(f"/api/author/{self.author.id}/publications/")

        # Assert
        self.assertEqual(summary["works_count"], 4)
        self.assertEqual(publications.data["count"], 4)

    # Proposals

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

    def test_proposals_count_matches_the_author_activity_proposals_list(self):
        # Arrange
        posts = [
            self._proposal(created_by=self.other_user, credited=[self.author]),
            self._proposal(created_by=self.user),
            self._proposal(
                created_by=self.user, credited=[self.other_user.author_profile]
            ),
            self._proposal(created_by=self.user, is_public=False),
            self._proposal(
                created_by=self.user, status=ResearchhubUnifiedDocument.PENDING
            ),
            self._proposal(created_by=self.user, is_removed=True),
        ]
        for post in posts:
            self._feed_entry(
                post, post.unified_document, post.created_by, post.authors.all()
            )

        # Act
        summary = self._get_summary()
        listed = self._author_activity_count(
            content_type="researchhubpost", document_type=PREREGISTRATION
        )

        # Assert
        self.assertEqual(summary["proposals_count"], 2)
        self.assertEqual(listed, summary["proposals_count"])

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

    # Hubs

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

    # Users the feed hides, and authors without a user

    def test_inactive_user_gets_zero_user_fields_and_loses_own_proposals(self):
        # Arrange
        self._proposal(created_by=self.user)
        self._proposal(created_by=self.other_user, credited=[self.author])
        proposal = self._proposal(created_by=self.other_user)
        self._review(proposal, self.user)
        self._rsc_gift(self.user, self._fundraise(proposal), 100)
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])

        # Act
        summary = self._get_summary()

        # Assert
        self.assertEqual(summary["proposals_count"], 1)
        self.assertEqual(summary["peer_reviews_count"], 0)
        self.assertEqual(summary["gifts_count"], 0)
        self.assertEqual(summary["funded_count"], 0)
        self.assertEqual(summary["given"], {"usd": 0.0, "rsc": 0.0})

    def test_proposals_published_by_an_inactive_user_are_left_out(self):
        # Arrange
        self._proposal(created_by=self.other_user, credited=[self.author])
        self.other_user.is_active = False
        self.other_user.save(update_fields=["is_active"])

        # Act
        summary = self._get_summary()

        # Assert
        self.assertEqual(summary["proposals_count"], 0)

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
        self._work()

        # Act
        cached = self._get_summary()
        invalidate_author_profile_caches(None, self.author.id)
        refreshed = self._get_summary()

        # Assert
        self.assertEqual(first["works_count"], 0)
        self.assertEqual(cached["works_count"], 0)
        self.assertEqual(refreshed["works_count"], 1)

    def test_own_profile_gets_fresh_figures_and_refreshes_the_cache(self):
        # Arrange
        self._get_summary()
        self._work()
        cached = self._get_summary()

        # Act
        self.client.force_authenticate(self.user)
        own = self._get_summary()
        self.client.force_authenticate(None)
        after = self._get_summary()

        # Assert
        self.assertEqual(cached["works_count"], 0)
        self.assertEqual(own["works_count"], 1)
        self.assertEqual(after["works_count"], 1)

    # Query shape

    def test_queries_start_from_the_authors_rows(self):
        # Arrange
        merged_author = Author.objects.create(
            first_name="Merged", last_name="Author", merged_with_author=self.author
        )
        hub = create_hub("Biology")
        self._work(hubs=(hub,))
        self._work(author=merged_author, hubs=(hub,))
        proposal = self._proposal(created_by=self.user, hubs=(hub,))
        self._proposal(created_by=self.other_user, credited=[self.author])
        fundraise = self._fundraise(proposal, rsc_holding=10)
        self._rsc_gift(self.user, fundraise, 5)
        self._usd_gift(self.user, fundraise, 100)
        self._pool_gift(self.user, self._pool(), 5)
        self._review(self._proposal(created_by=self.other_user), self.user)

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
