"""Counts and funding totals shown at the top of an author's public profile."""

from decimal import Decimal

from django.contrib.contenttypes.models import ContentType
from django.db.models import (
    Count,
    DecimalField,
    Exists,
    F,
    OuterRef,
    Q,
    Sum,
    Value,
)
from django.db.models.functions import Coalesce
from django.db.models.lookups import GreaterThan

from hub.models import Hub
from paper.related_models.authorship_model import Authorship
from purchase.models import FundingPool, Fundraise, Grant, Purchase
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from purchase.related_models.usd_fundraise_contribution_model import (
    UsdFundraiseContribution,
)
from purchase.services.overview_mixin import OverviewMixin
from researchhub_access_group.models import Permission
from researchhub_comment.constants.rh_comment_thread_types import (
    REVIEW_COMMENT_TYPES,
)
from researchhub_comment.related_models.rh_comment_model import RhCommentModel
from researchhub_comment.related_models.rh_comment_thread_model import (
    RhCommentThreadModel,
    exclude_orphaned_comments,
)
from researchhub_document.related_models.constants.document_type import (
    PREREGISTRATION,
)
from researchhub_document.related_models.researchhub_post_model import (
    ResearchhubPost,
    ResearchhubPostAuthor,
)
from researchhub_document.related_models.researchhub_unified_document_model import (
    ResearchhubUnifiedDocument,
)
from review.models import Review
from user.models import Author, User
from user.related_models.user_model import AI_EXPERT_EMAIL

TOP_HUBS_LIMIT = 5

RSC_AMOUNT_FIELD = DecimalField(max_digits=19, decimal_places=10)
ZERO_RSC = Value(Decimal(0), output_field=RSC_AMOUNT_FIELD)


class AuthorProfileSummaryService(OverviewMixin):
    """Aggregate an author's works, proposals, reviews and funding in SQL.

    The number of queries does not grow with how much the author has
    published or given. Each filter that starts from the author's own rows is
    a single ``IN`` over one subquery, a ``UNION`` or a list of ids, so
    Postgres can drive it from an index. An ``OR`` of two ``IN`` subqueries
    cannot become a semi-join, and Postgres then reads the whole table.
    """

    def get_summary(self, author: Author) -> dict:
        """Return the profile summary payload for ``author``."""
        user = self._listed_user(author)
        work_document_ids = self._work_document_ids(author)
        proposal_document_ids = self._proposal_document_ids(author, user)
        raised = self._raised(proposal_document_ids)
        gifts = self._gifts(user)

        return {
            "works_count": len(work_document_ids),
            "proposals_count": len(proposal_document_ids),
            "peer_reviews_count": self._peer_reviews_count(user),
            "funded_count": gifts["funded_count"],
            "gifts_count": gifts["gifts_count"],
            "given": gifts["given"],
            "raised": raised["raised"],
            "raised_proposals_count": raised["raised_proposals_count"],
            "top_hubs": self._top_hubs(
                set(work_document_ids) | set(proposal_document_ids)
            ),
        }

    @staticmethod
    def _listed_user(author: Author) -> User | None:
        """The author's user, unless the activity feed hides all they do.

        The feed drops every entry by an inactive (for example censored)
        user, so their reviews and gifts are left out here too.
        """
        user = author.user
        if user is None or not user.is_active:
            return None
        return user

    @staticmethod
    def _work_document_ids(author: Author) -> list[int]:
        """Ids of the documents the publications endpoint lists for the author.

        Authorships of authors merged into this one count too, and removed
        documents do not.
        """
        author_ids = Author.all_objects.filter(
            Q(id=author.id) | Q(merged_with_author=author)
        ).values("id")
        authored_document_ids = Authorship.objects.filter(
            author_id__in=author_ids
        ).values("paper__unified_document_id")
        return list(
            ResearchhubUnifiedDocument.objects.filter(
                id__in=authored_document_ids
            ).values_list("id", flat=True)
        )

    @staticmethod
    def _proposal_document_ids(author: Author, user: User | None) -> list[int]:
        """Ids of the public proposals the activity feed attributes to the author.

        A proposal belongs to the authors it credits. One that credits nobody
        belongs to the user who published it. The candidate posts are the
        union of those two sets, so Postgres only checks visibility on the
        author's own posts. The feed hides everything an inactive user
        published, so those proposals are left out too.
        """
        candidate_post_ids = ResearchhubPostAuthor.objects.filter(author=author).values(
            "researchhub_post_id"
        )
        if user is not None:
            credits_anyone = ResearchhubPostAuthor.objects.filter(
                researchhub_post=OuterRef("pk")
            )
            uncredited_post_ids = (
                ResearchhubPost.objects.filter(created_by_id=user.id)
                .filter(~Exists(credits_anyone))
                .values("id")
            )
            candidate_post_ids = candidate_post_ids.union(uncredited_post_ids)

        return list(
            ResearchhubPost.objects.publicly_visible()
            .filter(
                Q(created_by__isnull=True) | Q(created_by__is_active=True),
                id__in=candidate_post_ids,
                unified_document__document_type=PREREGISTRATION,
                unified_document__is_removed=False,
            )
            .order_by()
            .values_list("unified_document_id", flat=True)
            .distinct()
        )

    @staticmethod
    def _peer_reviews_count(user: User | None) -> int:
        """Scored public reviews the user wrote on public proposals.

        Matches the feed's peer review scope, which only lists reviews of
        proposals and hides every comment from the AI expert account. Keeps
        the reviews that carry a score, and leaves out reviews in private
        threads, which the comments API hides from the public.
        """
        if user is None or user.email == AI_EXPERT_EMAIL:
            return 0

        comment_content_type = ContentType.objects.get_for_model(RhCommentModel)
        post_content_type = ContentType.objects.get_for_model(ResearchhubPost)
        thread_content_type = ContentType.objects.get_for_model(RhCommentThreadModel)
        public_proposal_ids = (
            ResearchhubPost.objects.publicly_visible()
            .filter(
                unified_document__document_type=PREREGISTRATION,
                unified_document__is_removed=False,
            )
            .values("id")
        )
        has_score = Review.objects.filter(
            content_type=comment_content_type, object_id=OuterRef("pk")
        )
        # A correlated check rather than ``thread__permissions__isnull``, whose
        # join casts object_id and so reads every thread permission per review.
        is_private = Permission.objects.filter(
            content_type=thread_content_type, object_id=OuterRef("thread_id")
        )
        reviews = RhCommentModel.objects.filter(
            Exists(has_score),
            ~Exists(is_private),
            created_by_id=user.id,
            comment_type__in=REVIEW_COMMENT_TYPES,
            thread__content_type=post_content_type,
            thread__object_id__in=public_proposal_ids,
        )
        return exclude_orphaned_comments(reviews).count()

    def _gifts(self, user: User | None) -> dict:
        """Count and total the money the user gave to proposals and RFP pools.

        RSC gifts are paid fundraise contributions and paid funding pool
        contributions, without:

        - fundraise contributions that record a pool distribution. That RSC
          came from the pool's contributors, who are already counted, not
          from the user who distributed it.
        - contributions to closed fundraises. Closing a fundraise refunds
          every contribution, but the refund does not mark the purchase.

        USD gifts are fundraise contributions that were not refunded. ``given``
        values RSC at each gift's own exchange rate, like My Funding.
        """
        if user is None:
            return {
                "funded_count": 0,
                "gifts_count": 0,
                "given": {"usd": 0.0, "rsc": 0.0},
            }

        fundraise_gifts = (
            Purchase.objects.for_user(user.id)
            .funding_contributions()
            .filter(paid_status=Purchase.PAID, funding_distribution__isnull=True)
            .exclude(fundraise__status=Fundraise.CLOSED)
        )
        pool_gifts = Purchase.objects.for_user(user.id).filter(
            purchase_type=Purchase.FUNDING_POOL_CONTRIBUTION,
            content_type=ContentType.objects.get_for_model(FundingPool),
            paid_status=Purchase.PAID,
        )
        usd_gifts = UsdFundraiseContribution.objects.for_user(user.id).not_refunded()

        rsc_gifts = fundraise_gifts | pool_gifts
        rsc, rsc_usd_snapshot = self._sum_rsc_with_snapshot(rsc_gifts)
        usd_totals = usd_gifts.aggregate(
            count=Count("id"),
            cents=Coalesce(Sum("amount_cents"), 0),
        )
        usd = usd_totals["cents"] / 100

        # The UNION dedupes document ids without reading the document table.
        funded_document_ids = (
            Fundraise.objects.filter(id__in=fundraise_gifts.values("object_id"))
            .values("unified_document_id")
            .union(
                Fundraise.objects.filter(
                    id__in=usd_gifts.values("fundraise_id")
                ).values("unified_document_id"),
                Grant.objects.filter(
                    funding_pool__id__in=pool_gifts.values("object_id")
                ).values("unified_document_id"),
            )
        )

        return {
            "funded_count": funded_document_ids.count(),
            "gifts_count": rsc_gifts.count() + usd_totals["count"],
            "given": {
                "usd": round(rsc_usd_snapshot + usd, 2),
                "rsc": round(rsc + (RscExchangeRate.usd_to_rsc(usd) if usd else 0), 2),
            },
        }

    def _raised(self, proposal_document_ids: list[int]) -> dict:
        """Sum ``Fundraise.get_amount_raised`` over the proposals' fundraises.

        RSC raised is what each fundraise's escrow holds plus what it paid out;
        USD raised is the fundraise's contributions that were not refunded.
        The proposal count only counts proposals whose fundraise received
        funding, as ``Fundraise.has_received_funding`` defines it.
        """
        if not proposal_document_ids:
            return {
                "raised": self._money(Decimal(0), Decimal(0)),
                "raised_proposals_count": 0,
            }

        fundraises = Fundraise.objects.filter(
            unified_document_id__in=proposal_document_ids
        )
        escrow_rsc = F("escrow__amount_holding") + F("escrow__amount_paid")
        received_usd = UsdFundraiseContribution.objects.filter(
            fundraise=OuterRef("pk"), is_refunded=False, amount_cents__gt=0
        )
        rsc_totals = fundraises.aggregate(
            rsc=Coalesce(Sum(escrow_rsc), ZERO_RSC),
            proposals=Count(
                "unified_document_id",
                distinct=True,
                filter=Q(GreaterThan(escrow_rsc, 0)) | Q(Exists(received_usd)),
            ),
        )
        usd_cents = (
            UsdFundraiseContribution.objects.not_refunded()
            .filter(fundraise__in=fundraises)
            .sum_cents()
        )

        return {
            "raised": self._money(rsc_totals["rsc"], Decimal(usd_cents) / Decimal(100)),
            "raised_proposals_count": rsc_totals["proposals"],
        }

    @staticmethod
    def _top_hubs(document_ids: set[int]) -> list[dict]:
        """The topic hubs most often tagged on the author's works and proposals.

        Journal hubs name where a paper appeared rather than its subject, so
        they are left out, as are removed hubs.
        """
        if not document_ids:
            return []

        hubs = (
            Hub.objects.filter(
                related_documents__id__in=sorted(document_ids),
                is_removed=False,
            )
            .exclude(namespace=Hub.Namespace.JOURNAL)
            .annotate(document_count=Count("related_documents"))
            .order_by("-document_count", "name", "id")
            .values("id", "name", "slug")
        )
        return list(hubs[:TOP_HUBS_LIMIT])

    @staticmethod
    def _money(rsc: Decimal, usd: Decimal) -> dict:
        """Express an RSC amount plus a USD amount in each currency.

        Uses the latest exchange rate, which is only looked up when there is
        something to convert.
        """
        rsc_amount = float(rsc)
        usd_amount = float(usd)
        usd_from_rsc = RscExchangeRate.rsc_to_usd(rsc_amount) if rsc_amount else 0.0
        rsc_from_usd = RscExchangeRate.usd_to_rsc(usd_amount) if usd_amount else 0.0
        return {
            "usd": round(usd_from_rsc + usd_amount, 2),
            "rsc": round(rsc_amount + rsc_from_usd, 2),
        }
