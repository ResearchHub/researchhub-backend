"""
Ranking for proposals (the funding feed's ``best`` ordering).

1. Live proposals first: a fundraise with status ``OPEN`` whose ``end_date``
   has not passed. A fundraise that is still ``OPEN`` after its end date
   (under-funded ones are never completed automatically) counts as ended.
2. Live proposals sort by a half-life score, highest first:

       quality = W_AMOUNT  * ln(1 + raised_usd / 100)
               + W_REVIEW  * review_avg
               + W_UPVOTES * ln(1 + max(upvotes, 0))
       score   = (1 + quality) * 0.5 ** (age_days / HALF_LIFE_DAYS)

   So a proposal HALF_LIFE_DAYS newer needs half the quality points to rank
   level, and old proposals that raised a lot early drift down over time.
   Ranking by ``score`` is the same as ranking by its log2,

       rank = log2(1 + quality) + published_epoch_days / HALF_LIFE_DAYS

   which drops "now": the order of two proposals only changes when their
   signals change, not as time passes. Both SQL and Python sort on ``rank``.

   - ``raised_usd``: escrowed RSC (``amount_holding + amount_paid``) across
     all the proposal's fundraises at the latest rate, plus non-refunded USD
     contributions (Endaoment/DAF gifts never touch escrow). Without an
     exchange rate, RSC is valued at 1 USD.
   - ``review_avg``: plain average of assessed reviews on live comments;
     0 without any.
   - ``upvotes``: the post's vote score.
   - Age: the post's ``created_date``.
3. Proposals that are not live sort by when their fundraise ended, most recent
   first. Amount, reviews and upvotes are ignored for them, so an old, large
   closed proposal does not sit above one that just ended. See
   ``fundraise_ended_at`` for how "ended" is measured.
4. Newest first breaks any remaining tie.

The same rule is applied in SQL (``funding_feed?ordering=best``) and in
Python (applications nested in grant payloads).
"""

import math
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
    Func,
    IntegerField,
    Max,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Sum,
    Value,
    When,
    prefetch_related_objects,
)
from django.db.models.functions import Cast, Coalesce, Greatest, Least, Ln
from django.utils import timezone

from purchase.related_models.fundraise_model import Fundraise
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from purchase.related_models.usd_fundraise_contribution_model import (
    UsdFundraiseContribution,
)
from researchhub_comment.related_models.rh_comment_model import RhCommentModel
from review.models import Review

STATUS_OPEN = 0
STATUS_NOT_OPEN = 1

# Option A ("half-life score") settings, agreed with product (2026-11-24).
W_AMOUNT = 1.0
W_REVIEW = 1.0
W_UPVOTES = 1.0
HALF_LIFE_DAYS = 14.0

_SECONDS_PER_DAY = 86_400
_LN_2 = math.log(2)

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
    def __init__(self, usd_per_rsc=_UNSET, now: datetime | None = None):
        if usd_per_rsc is not _UNSET and usd_per_rsc is not None:
            usd_per_rsc = Decimal(str(usd_per_rsc))
        self._usd_per_rsc = usd_per_rsc
        self.now = now or timezone.now()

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

    @property
    def rsc_value_usd(self) -> Decimal:
        """USD value of one RSC; 1 when no rate exists (fresh dev databases)."""
        return self.usd_per_rsc or Decimal(1)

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

    def is_live(self, fundraise: Fundraise) -> bool:
        """``OPEN`` and not past its end date."""
        return fundraise.status == Fundraise.OPEN and (
            fundraise.end_date is None or fundraise.end_date > self.now
        )

    def status_bucket(self, fundraises: Iterable[Fundraise]) -> int:
        if any(self.is_live(fundraise) for fundraise in fundraises):
            return STATUS_OPEN
        return STATUS_NOT_OPEN

    @staticmethod
    def fundraise_ended_at(fundraise: Fundraise) -> datetime | None:
        """
        When a fundraise that is no longer live stopped taking funds.

        ``end_date`` is only the planned end: ``complete_fundraise`` and
        ``close_fundraise`` change the status without touching it, so a
        goal-met fundraise completed early keeps an end date in the future.
        Both always save the fundraise, which stamps ``updated_date`` with the
        completion/close time. For a closed or completed fundraise the earlier
        of the two is therefore the honest end: the close time when it closed
        early, the planned end date when it ran out and was closed later.
        A fundraise still ``OPEN`` past its end date was never closed, so its
        ``updated_date`` says nothing about the end; use ``end_date``.
        Matches SQL ``LEAST``, which skips NULLs.
        """
        if fundraise.status == Fundraise.OPEN:
            return fundraise.end_date or fundraise.updated_date
        dates = [d for d in (fundraise.end_date, fundraise.updated_date) if d]
        return min(dates) if dates else None

    def ended_at(self, post, fundraises: list[Fundraise]) -> datetime | None:
        """Latest end across the post's fundraises, else the post's creation."""
        ends = [d for d in map(self.fundraise_ended_at, fundraises) if d]
        return max(ends) if ends else post.created_date

    def amount_raised_usd(self, fundraises: Iterable[Fundraise]) -> Decimal:
        """Escrowed RSC valued in USD plus non-refunded USD contributions."""
        rsc = Decimal(0)
        usd_cents = 0
        for fundraise in fundraises:
            escrow = fundraise.escrow
            if escrow is not None:
                rsc += escrow.amount_holding + escrow.amount_paid
            usd_cents += self.usd_contribution_cents(fundraise)
        return rsc * self.rsc_value_usd + Decimal(usd_cents) / Decimal(100)

    @staticmethod
    def review_score(reviews: Iterable[Review]) -> float:
        scores = [
            review.score
            for review in reviews
            if review.is_assessed and not review.is_removed and review.score is not None
        ]
        return sum(scores) / len(scores) if scores else 0.0

    @staticmethod
    def quality(amount_usd, review_avg: float, upvotes: int) -> float:
        return (
            W_AMOUNT * math.log(1 + float(amount_usd) / 100)
            + W_REVIEW * review_avg
            + W_UPVOTES * math.log(1 + max(upvotes, 0))
        )

    @staticmethod
    def rank_score(quality: float, published: datetime | None) -> float:
        """log2(1 + quality) + published days / half-life; higher ranks first."""
        published_days = published.timestamp() / _SECONDS_PER_DAY if published else 0.0
        return math.log(1 + quality) / _LN_2 + published_days / HALF_LIFE_DAYS

    def sort_key(self, post, fundraises: list[Fundraise], reviews) -> tuple:
        """Ascending sort key; lower sorts first."""
        created = post.created_date.timestamp() if post.created_date else 0.0
        if self.status_bucket(fundraises) == STATUS_OPEN:
            quality = self.quality(
                self.amount_raised_usd(fundraises),
                self.review_score(reviews),
                post.score or 0,
            )
            return (
                STATUS_OPEN,
                0.0,
                -self.rank_score(quality, post.created_date),
                -created,
            )
        ended = self.ended_at(post, fundraises)
        return (
            STATUS_NOT_OPEN,
            -ended.timestamp() if ended else 0.0,
            0.0,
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
        has_live_fundraise = Exists(
            Fundraise.objects.filter(
                Q(end_date__isnull=True) | Q(end_date__gt=self.now),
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
        usd_cents_raised = (
            UsdFundraiseContribution.objects.filter(
                fundraise__unified_document_id=OuterRef("unified_document_id"),
                is_refunded=False,
            )
            .values("fundraise__unified_document_id")
            .annotate(total=Sum("amount_cents"))
            .values("total")
        )
        amount_usd = ExpressionWrapper(
            Cast(
                Coalesce(Subquery(rsc_raised, output_field=_AMOUNT_FIELD), Value(0)),
                FloatField(),
            )
            * Value(float(self.rsc_value_usd))
            + Cast(Coalesce(Subquery(usd_cents_raised), Value(0)), FloatField())
            / Value(100.0),
            output_field=FloatField(),
        )
        review_avg = Coalesce(
            Subquery(
                assessed_review_queryset()
                .filter(unified_document_id=OuterRef("unified_document_id"))
                .values("unified_document_id")
                .annotate(avg=Avg("score"))
                .values("avg"),
                output_field=FloatField(),
            ),
            Value(0.0),
            output_field=FloatField(),
        )
        upvotes = Cast(Greatest(Coalesce(F("score"), Value(0)), Value(0)), FloatField())
        quality = ExpressionWrapper(
            Value(W_AMOUNT) * Ln(Value(1.0) + amount_usd / Value(100.0))
            + Value(W_REVIEW) * review_avg
            + Value(W_UPVOTES) * Ln(Value(1.0) + upvotes),
            output_field=FloatField(),
        )
        published_days = Func(
            F("created_date"),
            template="EXTRACT(EPOCH FROM %(expressions)s)",
            output_field=FloatField(),
        ) / Value(float(_SECONDS_PER_DAY))
        rank_score = ExpressionWrapper(
            Ln(Value(1.0) + quality) / Value(_LN_2)
            + published_days / Value(HALF_LIFE_DAYS),
            output_field=FloatField(),
        )
        ended_at = (
            Fundraise.objects.filter(
                unified_document_id=OuterRef("unified_document_id")
            )
            .values("unified_document_id")
            .annotate(
                ended=Max(
                    Case(
                        When(
                            status=Fundraise.OPEN,
                            then=Coalesce("end_date", "updated_date"),
                        ),
                        default=Least("end_date", "updated_date"),
                        output_field=DateTimeField(),
                    )
                )
            )
            .values("ended")
        )

        # The score only ranks live proposals; the rest rank by when they
        # ended (NULL for live rows, so it never breaks their ties).
        return (
            queryset.annotate(
                ranking_status=Case(
                    When(has_live_fundraise, then=Value(STATUS_OPEN)),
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
                ranking_score=Case(
                    When(ranking_status=STATUS_OPEN, then=rank_score),
                    default=Value(0.0),
                    output_field=FloatField(),
                ),
            )
            .order_by(
                "ranking_status",
                F("ranking_ended_at").desc(nulls_last=True),
                "-ranking_score",
                "-created_date",
            )
        )
