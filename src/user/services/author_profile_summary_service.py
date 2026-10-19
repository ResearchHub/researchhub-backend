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
    QuerySet,
    Sum,
    Value,
)
from django.db.models.functions import Cast, Coalesce

from hub.models import Hub
from paper.related_models.authorship_model import Authorship
from purchase.models import FundingPool, Fundraise, Grant, Purchase
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from purchase.related_models.usd_fundraise_contribution_model import (
    UsdFundraiseContribution,
)
from researchhub_comment.constants.rh_comment_thread_types import (
    REVIEW_COMMENT_TYPES,
)
from researchhub_comment.related_models.rh_comment_model import RhCommentModel
from researchhub_comment.related_models.rh_comment_thread_model import (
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

# RSC amounts on Purchase are stored as text; cast them before summing.
RSC_AMOUNT_FIELD = DecimalField(max_digits=19, decimal_places=10)
ZERO_RSC = Value(Decimal(0), output_field=RSC_AMOUNT_FIELD)


class AuthorProfileSummaryService:
    """Aggregate an author's works, proposals, reviews and funding in SQL.

    Every figure is a count or sum computed by the database, so the number of
    queries does not grow with how much the author has published or given.
    """

    def get_summary(self, author: Author) -> dict:
        """Return the profile summary payload for ``author``."""
        works = self._works(author)
        proposals = self._proposals(author)
        proposal_document_ids = proposals.values("unified_document_id")
        raised = self._raised(proposal_document_ids)
        gifts = self._gifts(author.user_id)

        return {
            "works_count": works.count(),
            "proposals_count": proposal_document_ids.distinct().count(),
            "peer_reviews_count": self._peer_reviews_count(author.user),
            "funded_count": gifts["funded_count"],
            "gifts_count": gifts["gifts_count"],
            "given": gifts["given"],
            "raised": raised["raised"],
            "raised_proposals_count": raised["raised_proposals_count"],
            "top_hubs": self._top_hubs(works.values("id"), proposal_document_ids),
        }

    @staticmethod
    def _works(author: Author) -> QuerySet[ResearchhubUnifiedDocument]:
        """Documents the publications endpoint lists for the author.

        Authorships of authors merged into this one count too, and removed
        documents do not.
        """
        merged_authors = Author.all_objects.filter(merged_with_author=author)
        authored_document_ids = Authorship.objects.filter(
            Q(author=author) | Q(author_id__in=merged_authors.values("id"))
        ).values("paper__unified_document_id")
        return ResearchhubUnifiedDocument.objects.filter(id__in=authored_document_ids)

    @staticmethod
    def _proposals(author: Author) -> QuerySet[ResearchhubPost]:
        """Public proposals the author activity feed attributes to the author.

        A proposal belongs to the authors it credits. One that credits nobody
        belongs to the user who published it. Candidate ids come from the
        author's own rows so Postgres starts there instead of testing every
        public proposal.
        """
        credited_post_ids = ResearchhubPostAuthor.objects.filter(author=author).values(
            "researchhub_post_id"
        )
        belongs_to_author = Q(id__in=credited_post_ids)
        if author.user_id is not None:
            credits_anyone = ResearchhubPostAuthor.objects.filter(
                researchhub_post=OuterRef("pk")
            )
            uncredited_post_ids = (
                ResearchhubPost.objects.filter(created_by_id=author.user_id)
                .filter(~Exists(credits_anyone))
                .values("id")
            )
            belongs_to_author |= Q(id__in=uncredited_post_ids)

        return (
            ResearchhubPost.objects.publicly_visible()
            .filter(
                unified_document__document_type=PREREGISTRATION,
                unified_document__is_removed=False,
            )
            .filter(belongs_to_author)
        )

    @staticmethod
    def _peer_reviews_count(user: User | None) -> int:
        """Scored reviews the user wrote on public proposals.

        Matches the feed's peer review scope, which only lists reviews of
        proposals and hides every comment from the AI expert account, and
        keeps the reviews that carry a score.
        """
        if user is None or user.email == AI_EXPERT_EMAIL:
            return 0

        comment_content_type = ContentType.objects.get_for_model(RhCommentModel)
        post_content_type = ContentType.objects.get_for_model(ResearchhubPost)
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
        reviews = RhCommentModel.objects.filter(
            Exists(has_score),
            created_by_id=user.id,
            comment_type__in=REVIEW_COMMENT_TYPES,
            thread__content_type=post_content_type,
            thread__object_id__in=public_proposal_ids,
        )
        return exclude_orphaned_comments(reviews).count()

    def _gifts(self, user_id: int | None) -> dict:
        """Count and total the money the user gave to proposals and RFP pools.

        RSC gifts are paid fundraise contributions and paid funding pool
        contributions. Fundraise contributions that record a pool distribution
        are left out: that RSC came from the pool's contributors, who are
        already counted, not from the user who distributed it. USD gifts are
        fundraise contributions that were not refunded.
        """
        if user_id is None:
            return {
                "funded_count": 0,
                "gifts_count": 0,
                "given": self._money(Decimal(0), Decimal(0)),
            }

        fundraise_gifts = (
            Purchase.objects.for_user(user_id)
            .funding_contributions()
            .filter(paid_status=Purchase.PAID, funding_distribution__isnull=True)
        )
        pool_gifts = Purchase.objects.for_user(user_id).filter(
            purchase_type=Purchase.FUNDING_POOL_CONTRIBUTION,
            content_type=ContentType.objects.get_for_model(FundingPool),
            paid_status=Purchase.PAID,
        )
        usd_gifts = UsdFundraiseContribution.objects.for_user(user_id).not_refunded()

        rsc_totals = (fundraise_gifts | pool_gifts).aggregate(
            count=Count("id"),
            rsc=Coalesce(Sum(Cast("amount", RSC_AMOUNT_FIELD)), ZERO_RSC),
        )
        usd_totals = usd_gifts.aggregate(
            count=Count("id"),
            cents=Coalesce(Sum("amount_cents"), 0),
        )

        funded_fundraises = Fundraise.objects.filter(
            Q(id__in=fundraise_gifts.values("object_id"))
            | Q(id__in=usd_gifts.values("fundraise_id"))
        )
        funded_grants = Grant.objects.filter(
            funding_pool__id__in=pool_gifts.values("object_id")
        )
        funded_count = ResearchhubUnifiedDocument.all_objects.filter(
            Q(id__in=funded_fundraises.values("unified_document_id"))
            | Q(id__in=funded_grants.values("unified_document_id"))
        ).count()

        return {
            "funded_count": funded_count,
            "gifts_count": rsc_totals["count"] + usd_totals["count"],
            "given": self._money(
                rsc_totals["rsc"], Decimal(usd_totals["cents"]) / Decimal(100)
            ),
        }

    def _raised(self, proposal_document_ids: QuerySet) -> dict:
        """Sum ``Fundraise.get_amount_raised`` over the proposals' fundraises.

        RSC raised is what each fundraise's escrow holds plus what it paid out;
        USD raised is the fundraise's contributions that were not refunded.
        """
        fundraises = Fundraise.objects.filter(
            unified_document_id__in=proposal_document_ids
        )
        rsc_totals = fundraises.aggregate(
            rsc=Coalesce(
                Sum(F("escrow__amount_holding") + F("escrow__amount_paid")),
                ZERO_RSC,
            ),
            proposals=Count("unified_document_id", distinct=True),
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
    def _top_hubs(
        work_document_ids: QuerySet, proposal_document_ids: QuerySet
    ) -> list[dict]:
        """The topic hubs most often tagged on the author's works and proposals.

        Journal hubs name where a paper appeared rather than its subject, so
        they are left out, as are removed hubs.
        """
        hubs = (
            Hub.objects.filter(
                Q(related_documents__id__in=work_document_ids)
                | Q(related_documents__id__in=proposal_document_ids),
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
