"""Counts, roles and funding shown on an author's public profile."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from django.contrib.contenttypes.models import ContentType
from django.db.models import (
    Count,
    DecimalField,
    Exists,
    F,
    FloatField,
    Max,
    OuterRef,
    Q,
    QuerySet,
    Sum,
    Value,
)
from django.db.models.functions import Cast, Coalesce
from django.db.models.lookups import GreaterThan

from feed.feed_visibility import exclude_hidden_feed_entries
from feed.models import FeedEntry
from purchase.models import FundingPool, Fundraise, Grant, Purchase
from purchase.related_models.constants.currency import RSC, USD
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from purchase.related_models.usd_fundraise_contribution_model import (
    UsdFundraiseContribution,
)
from researchhub_access_group.models import Permission
from researchhub_comment.constants.rh_comment_thread_types import (
    REVIEW_COMMENT_TYPES,
)
from researchhub_comment.related_models.rh_comment_model import RhCommentModel
from researchhub_comment.related_models.rh_comment_thread_model import (
    RhCommentThreadModel,
    exclude_orphaned_comments,
    match_hidden_comment_on_entry,
)
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PAPER,
    PREREGISTRATION,
)
from researchhub_document.related_models.researchhub_post_model import (
    ResearchhubPost,
)
from researchhub_document.related_models.researchhub_unified_document_model import (
    ResearchhubUnifiedDocument,
)
from review.models import Review
from user.models import Author, User
from user.related_models.user_model import AI_EXPERT_EMAIL

# A Funder has given at least this much (USD), or has posted an RFP.
FUNDER_MIN_GIVEN_USD = 1000
# A Peer reviewer has had more than two of their reviews assessed by the
# Foundation.
PEER_REVIEWER_MIN_ASSESSED_REVIEWS = 3

RSC_AMOUNT_FIELD = DecimalField(max_digits=19, decimal_places=10)
ZERO_RSC = Value(Decimal(0), output_field=RSC_AMOUNT_FIELD)


@dataclass
class WorkGift:
    """What one user gave to one proposal or RFP, across all their gifts."""

    document_type: str
    rsc: float = 0.0
    # The RSC gifts valued in USD at each gift's own exchange rate.
    rsc_usd: float = 0.0
    usd: float = 0.0
    count: int = 0
    latest: datetime | None = None

    def add(self, rsc=0.0, rsc_usd=0.0, usd=0.0, count=0, latest=None):
        self.rsc += rsc
        self.rsc_usd += rsc_usd
        self.usd += usd
        self.count += count
        if latest is not None and (self.latest is None or latest > self.latest):
            self.latest = latest


class AuthorProfileSummaryService:
    """Aggregate an author's proposals, RFPs, reviews, comments and gifts in SQL.

    The number of queries does not grow with how much the author has
    published or given. Each filter that starts from the author's own rows is
    a single ``IN`` over one subquery or a list of ids, so Postgres can drive
    it from an index.
    """

    def get_summary(self, author: Author) -> dict:
        """Return the profile summary payload for ``author``."""
        user = self._listed_user(author)
        proposal_document_ids = self._proposal_document_ids(user)
        raised = self._raised(proposal_document_ids)
        rfps = self._rfps(user)
        peer_reviews = self._peer_reviews_counts(user)
        comments_count = self._comments_count(author, user)
        gifts = self.gifts_by_work(user)
        given = self._given(gifts.values())

        return {
            "proposals_count": len(proposal_document_ids),
            "raised": raised["raised"],
            "raised_proposals_count": raised["raised_proposals_count"],
            "rfps_count": rfps["count"],
            "rfp_budget": rfps["budget"],
            "peer_reviews_count": peer_reviews["count"],
            "assessed_peer_reviews_count": peer_reviews["assessed"],
            "comments_count": comments_count,
            "funded_count": len(gifts),
            "gifts_count": sum(gift.count for gift in gifts.values()),
            "given": given,
            "roles": {
                "is_funder": given["usd"] >= FUNDER_MIN_GIVEN_USD or rfps["count"] > 0,
                "is_editor": user is not None and user.is_hub_editor(),
                "is_peer_reviewer": peer_reviews["assessed"]
                >= PEER_REVIEWER_MIN_ASSESSED_REVIEWS,
            },
        }

    def get_funding_given(self, author: Author) -> list[dict]:
        """Every proposal and RFP the author's user gave to, largest gift first.

        One row per work, totalling all of the user's gifts to it. The rows
        add up to the summary's ``given``, ``funded_count`` and
        ``gifts_count``.
        """
        gifts = self.gifts_by_work(self._listed_user(author))
        if not gifts:
            return []

        posts = {}
        for post in ResearchhubPost.objects.filter(
            unified_document_id__in=list(gifts)
        ).order_by("id"):
            posts.setdefault(post.unified_document_id, post)

        rows = []
        for document_id, gift in gifts.items():
            post = posts.get(document_id)
            rows.append(
                {
                    "unified_document": {
                        "id": document_id,
                        "title": post.title if post else "",
                        "slug": post.slug if post else "",
                        "document_type": gift.document_type,
                    },
                    "post_id": post.id if post else None,
                    "image_url": post.get_image_url() if post else None,
                    "amount": self._money_given(gift.rsc, gift.rsc_usd, gift.usd),
                    "contributions_count": gift.count,
                    "latest_date": gift.latest.isoformat() if gift.latest else None,
                }
            )
        rows.sort(
            key=lambda row: (-row["amount"]["usd"], -row["unified_document"]["id"])
        )
        return rows

    @staticmethod
    def hide_funding_given(summary: dict) -> dict:
        """``summary`` as visitors see it when the author keeps their giving private.

        Leaves out what they gave and to how many works. They stay a Funder
        only for posting an RFP, which their public RFPs show anyway.
        """
        return {
            **summary,
            "given": None,
            "funded_count": None,
            "gifts_count": None,
            "roles": {**summary["roles"], "is_funder": summary["rfps_count"] > 0},
        }

    @staticmethod
    def _listed_user(author: Author) -> User | None:
        """The author's user, unless the activity feed hides all they do.

        The feed drops every entry by an inactive (for example censored)
        user, so their proposals, reviews and gifts are left out here too.
        """
        user = author.user
        if user is None or not user.is_active:
            return None
        return user

    @staticmethod
    def _proposal_document_ids(user: User | None) -> list[int]:
        """Ids of the public proposals the user published.

        The proposals ``funding_feed?created_by=`` lists for a visitor:
        approved, not removed and publicly visible.
        """
        if user is None:
            return []
        return list(
            ResearchhubPost.objects.publicly_visible()
            .filter(
                created_by_id=user.id,
                document_type=PREREGISTRATION,
                unified_document__is_removed=False,
                unified_document__status=ResearchhubUnifiedDocument.APPROVED,
            )
            .order_by()
            .values_list("unified_document_id", flat=True)
            .distinct()
        )

    @staticmethod
    def _rfps(user: User | None) -> dict:
        """Count and budget of the RFPs ``grant_feed?created_by=`` lists.

        Those are the user's public grant posts that are not removed or hidden
        from feeds, whose grant has passed moderation (open, closed or
        completed). Private RFPs are left out, as the feed leaves them out for
        visitors.
        """
        zero = {"count": 0, "budget": {"usd": 0.0, "rsc": 0.0}}
        if user is None:
            return zero

        listed_document_ids = (
            ResearchhubPost.objects.publicly_visible()
            .filter(
                created_by_id=user.id,
                document_type=GRANT,
                unified_document__is_removed=False,
            )
            .exclude(unified_document__document_filter__is_excluded_in_feed=True)
            .values("unified_document_id")
        )
        totals = (
            Grant.objects.filter(unified_document_id__in=listed_document_ids)
            .exclude(status__in=Grant.PENDING_MODERATION_STATUSES)
            .aggregate(
                count=Count("unified_document_id", distinct=True),
                usd=Coalesce(Sum("amount", filter=Q(currency=USD)), Decimal(0)),
                rsc=Coalesce(Sum("amount", filter=Q(currency=RSC)), Decimal(0)),
            )
        )
        if not totals["count"]:
            return zero

        usd = float(totals["usd"])
        rsc = float(totals["rsc"])
        return {
            "count": totals["count"],
            "budget": {
                "usd": round(usd + (RscExchangeRate.rsc_to_usd(rsc) if rsc else 0), 2),
                "rsc": round(rsc + (RscExchangeRate.usd_to_rsc(usd) if usd else 0), 2),
            },
        }

    @staticmethod
    def _peer_reviews_counts(user: User | None) -> dict:
        """Scored public reviews the user wrote on public proposals, and how
        many of them the Foundation assessed.

        Matches the feed's peer review scope, which only lists reviews of
        proposals and hides every comment from the AI expert account. Keeps
        the reviews that carry a score, and leaves out reviews in private
        threads, which the comments API hides from the public. A review is
        assessed as the proposal's own review count has it: its score row
        marked ``is_assessed`` and not removed.
        """
        if user is None or user.email == AI_EXPERT_EMAIL:
            return {"count": 0, "assessed": 0}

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
        has_assessed_score = has_score.filter(is_assessed=True, is_removed=False)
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
        ).annotate(has_assessed_score=Exists(has_assessed_score))
        return exclude_orphaned_comments(reviews).aggregate(
            count=Count("id"),
            assessed=Count("id", filter=Q(has_assessed_score=True)),
        )

    @staticmethod
    def _comments_count(author: Author, user: User | None) -> int:
        """Comments ``author_activity?scope=comments`` lists for a visitor.

        Everything the author wrote that is not a review: discussion comments,
        replies, author updates and answers. Like the feed, counts entries
        credited to the author (or published by them, when nobody is
        credited) on public documents that are not papers, and leaves out
        removed comments, replies under removed ones, entries moderators hid
        and comments from the AI expert account.
        """
        if user is None or user.email == AI_EXPERT_EMAIL:
            return 0

        comment_content_type = ContentType.objects.get_for_model(RhCommentModel)
        authored = FeedEntry.objects.filter(content_type=comment_content_type)
        # Ids first, as the feed reads them, so Postgres fetches the author's
        # few entries by primary key instead of testing every comment entry.
        entry_ids = [
            *authored.filter(authors=author.id).values_list("id", flat=True),
            *authored.filter(
                user__author_profile=author.id, authors__isnull=True
            ).values_list("id", flat=True),
        ]
        if not entry_ids:
            return 0

        is_review = Exists(
            RhCommentModel.objects.filter(
                pk=OuterRef("object_id"), comment_type__in=REVIEW_COMMENT_TYPES
            )
        )
        public_document_ids = ResearchhubPost.objects.publicly_visible().values(
            "unified_document_id"
        )
        entries = (
            exclude_hidden_feed_entries(FeedEntry.objects.filter(id__in=entry_ids))
            .exclude(
                unified_document__document_type=GRANT,
                unified_document__document_filter__is_excluded_in_feed=True,
            )
            .exclude(unified_document__document_type=PAPER)
            .exclude(user__is_active=False)
            .exclude(user__email=AI_EXPERT_EMAIL)
            .exclude(match_hidden_comment_on_entry())
            .exclude(is_review)
            .filter(
                unified_document_id__in=public_document_ids,
                unified_document__is_removed=False,
            )
        )
        return entries.count()

    def gifts_by_work(self, user: User | None) -> dict[int, WorkGift]:
        """The user's gifts to proposals and RFP pools, keyed by document id.

        Counted:

        - paid RSC contributions to a proposal's fundraise, except those that
          record a pool distribution (that RSC came from the pool's
          contributors) and those to closed fundraises (closing refunds them
          without marking the purchase);
        - USD contributions made straight to a proposal, not refunded;
        - paid RSC gifts to an RFP's funding pool;
        - USD gifts to an RFP's funding pool, not refunded. The proposal rows
          later allocated from such a gift are the same money, so they are
          not counted again.

        Gifts to removed documents, and to works visitors cannot see (private
        or not yet through moderation), are left out.
        """
        if user is None:
            return {}

        fundraise_rsc = self._rsc_by_object(
            Purchase.objects.for_user(user.id)
            .funding_contributions()
            .filter(paid_status=Purchase.PAID, funding_distribution__isnull=True)
            .exclude(fundraise__status=Fundraise.CLOSED)
        )
        fundraise_usd = self._usd_by(
            UsdFundraiseContribution.objects.direct().for_user(user.id).not_refunded(),
            "fundraise_id",
        )
        pool_rsc = self._rsc_by_object(
            Purchase.objects.for_user(user.id).filter(
                purchase_type=Purchase.FUNDING_POOL_CONTRIBUTION,
                content_type=ContentType.objects.get_for_model(FundingPool),
                paid_status=Purchase.PAID,
            )
        )
        pool_usd = self._usd_by(
            UsdFundraiseContribution.objects.pool_gifts()
            .for_user(user.id)
            .not_refunded(),
            "funding_pool_id",
        )

        public_document_ids = ResearchhubPost.objects.publicly_visible().values(
            "unified_document_id"
        )
        fundraise_ids = set(fundraise_rsc) | set(fundraise_usd)
        fundraise_documents = (
            dict(
                Fundraise.objects.filter(
                    id__in=fundraise_ids,
                    unified_document__is_removed=False,
                    unified_document_id__in=public_document_ids,
                ).values_list("id", "unified_document_id")
            )
            if fundraise_ids
            else {}
        )
        pool_ids = set(pool_rsc) | set(pool_usd)
        pool_documents = (
            dict(
                FundingPool.objects.filter(
                    id__in=pool_ids,
                    grant__unified_document__is_removed=False,
                    grant__unified_document_id__in=public_document_ids,
                ).values_list("id", "grant__unified_document_id")
            )
            if pool_ids
            else {}
        )

        gifts: dict[int, WorkGift] = {}
        for rows, documents, document_type in (
            (fundraise_rsc, fundraise_documents, PREREGISTRATION),
            (fundraise_usd, fundraise_documents, PREREGISTRATION),
            (pool_rsc, pool_documents, GRANT),
            (pool_usd, pool_documents, GRANT),
        ):
            for object_id, values in rows.items():
                document_id = documents.get(object_id)
                if document_id is None:
                    continue
                gift = gifts.setdefault(document_id, WorkGift(document_type))
                gift.add(**values)
        return gifts

    @staticmethod
    def _rsc_by_object(purchases: QuerySet) -> dict[int, dict]:
        """RSC totals of purchases per ``object_id``, valued at each one's rate.

        Purchases from before rates were recorded are valued at the latest
        rate, like My Funding.
        """
        grouped = (
            purchases.annotate(amount_float=Cast("amount", FloatField()))
            .order_by()
            .values("object_id")
            .annotate(
                rsc=Coalesce(Sum("amount_float"), 0.0),
                with_rate=Coalesce(
                    Sum(
                        F("amount_float") * F("rsc_usd_rate"),
                        filter=Q(rsc_usd_rate__isnull=False),
                        output_field=FloatField(),
                    ),
                    0.0,
                ),
                without_rate=Coalesce(
                    Sum("amount_float", filter=Q(rsc_usd_rate__isnull=True)), 0.0
                ),
                count=Count("id"),
                latest=Max("created_date"),
            )
        )
        rows = {}
        rate = None
        for row in grouped:
            rsc_usd = row["with_rate"]
            if row["without_rate"] > 0:
                if rate is None:
                    rate = RscExchangeRate.rsc_to_usd(1)
                rsc_usd += row["without_rate"] * rate
            rows[row["object_id"]] = {
                "rsc": row["rsc"],
                "rsc_usd": rsc_usd,
                "count": row["count"],
                "latest": row["latest"],
            }
        return rows

    @staticmethod
    def _usd_by(contributions: QuerySet, key: str) -> dict[int, dict]:
        """USD totals of contributions per ``key`` (fundraise or pool id)."""
        grouped = (
            contributions.order_by()
            .values(key)
            .annotate(
                cents=Coalesce(Sum("amount_cents"), 0),
                count=Count("id"),
                latest=Max("created_date"),
            )
        )
        return {
            row[key]: {
                "usd": row["cents"] / 100,
                "count": row["count"],
                "latest": row["latest"],
            }
            for row in grouped
        }

    def _given(self, gifts) -> dict:
        """Total of ``gifts`` in each currency."""
        rsc = rsc_usd = usd = 0.0
        for gift in gifts:
            rsc += gift.rsc
            rsc_usd += gift.rsc_usd
            usd += gift.usd
        return self._money_given(rsc, rsc_usd, usd)

    @staticmethod
    def _money_given(rsc: float, rsc_usd: float, usd: float) -> dict:
        """Express RSC gifts plus USD gifts in each currency.

        RSC is valued in USD at each gift's own rate (``rsc_usd``), like My
        Funding; USD is converted to RSC at the latest rate.
        """
        return {
            "usd": round(rsc_usd + usd, 2),
            "rsc": round(rsc + (RscExchangeRate.usd_to_rsc(usd) if usd else 0), 2),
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
