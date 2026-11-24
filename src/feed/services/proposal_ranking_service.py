"""
Ranking for proposals (the funding feed's ``best`` ordering).

Proposals are ordered by strict tiers. Each tier only breaks ties left by the
tiers above it, so a funded proposal always stays above an unfunded one, no
matter its reviews or upvotes.

1. Fundraise open first, then everything else (closed, or no fundraise).

Open proposals then sort by:

2. Amount raised, highest first, in RSC: escrowed RSC (``amount_holding +
   amount_paid``) plus non-refunded USD contributions converted at the latest
   rate, the same total ``Fundraise.get_amount_raised(RSC)`` returns. USD gifts
   (Endaoment/DAF) never touch escrow, so they must be added separately. If no
   exchange rate exists, USD contributions are left out.
3. Review score, highest first: the plain average of assessed reviews.
   Proposals without assessed reviews count as 0.
4. Upvotes (the post's vote score), highest first.
5. Newest first.

Proposals without an open fundraise sort by when their fundraise ended, most
recent first, then newest first. Amount, reviews and upvotes are ignored for
them, so an old, large closed proposal does not sit above one that just ended.
See ``fundraise_ended_at`` for how "ended" is measured.

The same rule is applied in SQL (``funding_feed?ordering=best``) and in
Python (applications nested in grant payloads).
"""

from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal

from django.contrib.contenttypes.models import ContentType
from django.db.models import (
    Avg,
    Case,
    DateTimeField,
    DecimalField,
    Exists,
    ExpressionWrapper,
    F,
    FloatField,
    IntegerField,
    Max,
    OuterRef,
    QuerySet,
    Subquery,
    Sum,
    Value,
    When,
    prefetch_related_objects,
)
from django.db.models.functions import Cast, Coalesce, Least

from purchase.related_models.fundraise_model import Fundraise
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from purchase.related_models.usd_fundraise_contribution_model import (
    UsdFundraiseContribution,
)
from researchhub_comment.related_models.rh_comment_model import RhCommentModel
from review.models import Review

STATUS_OPEN = 0
STATUS_NOT_OPEN = 1

_AMOUNT_FIELD = DecimalField(max_digits=19, decimal_places=10)

_UNSET = object()


def assessed_review_queryset() -> QuerySet:
    """Reviews that count toward a proposal's score."""
    active_comment = RhCommentModel.objects.filter(
        id=OuterRef("object_id"), is_removed=False
    )
    return Review.objects.filter(
        is_removed=False,
        is_assessed=True,
        content_type=ContentType.objects.get_for_model(RhCommentModel),
    ).filter(Exists(active_comment))


class ProposalRankingService:
    def __init__(self, usd_per_rsc=_UNSET):
        if usd_per_rsc is not _UNSET and usd_per_rsc is not None:
            usd_per_rsc = Decimal(str(usd_per_rsc))
        self._usd_per_rsc = usd_per_rsc

    @property
    def usd_per_rsc(self) -> Decimal | None:
        """Latest USD per RSC, or None when no rate exists."""
        if self._usd_per_rsc is _UNSET:
            try:
                rate = RscExchangeRate.get_latest()
            except AttributeError:
                rate = None
            self._usd_per_rsc = Decimal(str(rate)) if rate else None
        return self._usd_per_rsc

    def usd_cents_to_rsc(self, usd_cents) -> Decimal:
        rate = self.usd_per_rsc
        if not usd_cents or not rate:
            return Decimal(0)
        return Decimal(usd_cents) / Decimal(100) / rate

    @staticmethod
    def usd_contribution_cents(fundraise: Fundraise) -> int:
        """Non-refunded USD contributions, from an annotation or prefetch."""
        annotated = getattr(fundraise, "annotated_usd_contributions_cents", None)
        if annotated is not None:
            return annotated
        contributions = getattr(fundraise, "usd_contributions", None)
        if contributions is None:
            return 0
        return sum(
            contribution.amount_cents
            for contribution in contributions.all()
            if not contribution.is_refunded
        )

    @staticmethod
    def status_bucket(fundraise: Fundraise | None) -> int:
        if fundraise is not None and fundraise.status == Fundraise.OPEN:
            return STATUS_OPEN
        return STATUS_NOT_OPEN

    @staticmethod
    def fundraise_ended_at(fundraise: Fundraise) -> datetime | None:
        """
        When a fundraise that is no longer open stopped taking funds.

        ``end_date`` is only the planned end: ``complete_fundraise`` and
        ``close_fundraise`` change the status without touching it, so a
        goal-met fundraise completed early keeps an end date in the future.
        Both always save the fundraise, which stamps ``updated_date`` with the
        completion/close time. The earlier of the two is therefore the honest
        end: the close time when it closed early, the planned end date when it
        ran out and was closed later. Matches SQL ``LEAST``, which skips NULLs.
        """
        dates = [d for d in (fundraise.end_date, fundraise.updated_date) if d]
        return min(dates) if dates else None

    def ended_at(self, post, fundraises: list[Fundraise]) -> datetime | None:
        """Latest end across the post's fundraises, else the post's creation."""
        ends = [d for d in map(self.fundraise_ended_at, fundraises) if d]
        return max(ends) if ends else post.created_date

    def amount_raised(self, fundraises: Iterable[Fundraise]) -> Decimal:
        """Escrowed RSC plus USD contributions converted to RSC."""
        total = Decimal(0)
        usd_cents = 0
        for fundraise in fundraises:
            escrow = fundraise.escrow
            if escrow is not None:
                total += escrow.amount_holding + escrow.amount_paid
            usd_cents += self.usd_contribution_cents(fundraise)
        return total + self.usd_cents_to_rsc(usd_cents)

    @staticmethod
    def review_score(reviews: Iterable[Review]) -> float:
        scores = [
            review.score
            for review in reviews
            if review.is_assessed and not review.is_removed and review.score is not None
        ]
        return sum(scores) / len(scores) if scores else 0.0

    def sort_key(self, post, fundraises: list[Fundraise], reviews) -> tuple:
        """Ascending sort key; lower sorts first."""
        created = post.created_date.timestamp() if post.created_date else 0.0
        is_open = any(self.status_bucket(f) == STATUS_OPEN for f in fundraises)
        if is_open:
            return (
                STATUS_OPEN,
                0.0,
                -self.amount_raised(fundraises),
                -self.review_score(reviews),
                -(post.score or 0),
                -created,
            )
        ended = self.ended_at(post, fundraises)
        return (
            STATUS_NOT_OPEN,
            -ended.timestamp() if ended else 0.0,
            Decimal(0),
            0.0,
            0,
            -created,
        )

    def sort_grant_applications(self, applications: Iterable) -> list:
        """Order a grant's applications by the ranking."""
        applications = list(applications)
        prefetch_related_objects(
            applications,
            "preregistration_post__unified_document__fundraises__escrow",
            "preregistration_post__unified_document__fundraises__usd_contributions",
            "preregistration_post__unified_document__reviews",
        )
        keyed = []
        for application in applications:
            post = application.preregistration_post
            ud = getattr(post, "unified_document", None) if post else None
            if post is None or ud is None:
                keyed.append(((STATUS_NOT_OPEN + 1,), application))
                continue
            key = self.sort_key(post, list(ud.fundraises.all()), ud.reviews.all())
            keyed.append((key, application))
        keyed.sort(key=lambda pair: pair[0])
        return [application for _, application in keyed]

    def order_posts(self, queryset: QuerySet) -> QuerySet:
        has_open_fundraise = Exists(
            Fundraise.objects.filter(
                unified_document_id=OuterRef("unified_document_id"),
                status=Fundraise.OPEN,
            )
        )
        rsc_raised = (
            Fundraise.objects.filter(
                unified_document_id=OuterRef("unified_document_id")
            )
            .values("unified_document_id")
            .annotate(total=Sum(F("escrow__amount_holding") + F("escrow__amount_paid")))
            .values("total")
        )
        amount_raised = Coalesce(
            Subquery(rsc_raised, output_field=_AMOUNT_FIELD),
            Value(0),
            output_field=_AMOUNT_FIELD,
        )
        rate = self.usd_per_rsc
        if rate:
            usd_cents_raised = (
                UsdFundraiseContribution.objects.filter(
                    fundraise__unified_document_id=OuterRef("unified_document_id"),
                    is_refunded=False,
                )
                .values("fundraise__unified_document_id")
                .annotate(total=Sum("amount_cents"))
                .values("total")
            )
            usd_in_rsc = ExpressionWrapper(
                Cast(
                    Coalesce(Subquery(usd_cents_raised), Value(0)),
                    _AMOUNT_FIELD,
                )
                / Value(Decimal(100) * rate, output_field=_AMOUNT_FIELD),
                output_field=_AMOUNT_FIELD,
            )
            amount_raised = ExpressionWrapper(
                amount_raised + usd_in_rsc, output_field=_AMOUNT_FIELD
            )
        ended_at = (
            Fundraise.objects.filter(
                unified_document_id=OuterRef("unified_document_id")
            )
            .values("unified_document_id")
            .annotate(ended=Max(Least("end_date", "updated_date")))
            .values("ended")
        )
        review_score = (
            assessed_review_queryset()
            .filter(unified_document_id=OuterRef("unified_document_id"))
            .values("unified_document_id")
            .annotate(avg=Avg("score"))
            .values("avg")
        )

        # Amount, reviews and upvotes only rank open proposals; the rest rank
        # by when they ended (NULL for open rows, so it never breaks their ties).
        return (
            queryset.annotate(
                ranking_status=Case(
                    When(has_open_fundraise, then=Value(STATUS_OPEN)),
                    default=Value(STATUS_NOT_OPEN),
                    output_field=IntegerField(),
                ),
            )
            .annotate(
                ranking_ended_at=Case(
                    When(ranking_status=STATUS_OPEN, then=Value(None)),
                    default=Coalesce(Subquery(ended_at), F("created_date")),
                    output_field=DateTimeField(),
                ),
                ranking_amount_raised=Case(
                    When(ranking_status=STATUS_OPEN, then=amount_raised),
                    default=Value(0),
                    output_field=_AMOUNT_FIELD,
                ),
                ranking_review_score=Case(
                    When(
                        ranking_status=STATUS_OPEN,
                        then=Coalesce(
                            Subquery(review_score, output_field=FloatField()),
                            Value(0.0),
                            output_field=FloatField(),
                        ),
                    ),
                    default=Value(0.0),
                    output_field=FloatField(),
                ),
                ranking_upvotes=Case(
                    When(
                        ranking_status=STATUS_OPEN, then=Coalesce(F("score"), Value(0))
                    ),
                    default=Value(0),
                    output_field=IntegerField(),
                ),
            )
            .order_by(
                "ranking_status",
                F("ranking_ended_at").desc(nulls_last=True),
                "-ranking_amount_raised",
                "-ranking_review_score",
                "-ranking_upvotes",
                "-created_date",
            )
        )
