from decimal import Decimal
from typing import Any

from django.db.models import (
    Avg,
    Case,
    Count,
    DateTimeField,
    DecimalField,
    Exists,
    ExpressionWrapper,
    F,
    FloatField,
    IntegerField,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Cast, Coalesce
from django.utils import timezone
from rest_framework.filters import OrderingFilter
from rest_framework.request import Request

from feed.models import FeaturedItem
from feed.services.proposal_ranking_service import ProposalRankingService
from purchase.related_models.funding_pool_model import FundingPool
from purchase.related_models.fundraise_model import Fundraise
from purchase.related_models.grant_application_model import GrantApplication
from purchase.related_models.grant_model import Grant
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from purchase.related_models.usd_fundraise_contribution_model import (
    UsdFundraiseContribution,
)
from review.models import Review

USD_TOTAL_FIELD = DecimalField(max_digits=30, decimal_places=10)


class FundOrderingFilter(OrderingFilter):
    """Custom ordering filter for grants and fundraises with best sorting logic."""

    def filter_queryset(
        self, request: Request, queryset: QuerySet, view: Any
    ) -> QuerySet:
        """Apply filtering and sorting to the queryset."""
        model_config = self._get_model_config(view)
        queryset = self._apply_include_ended_filter(
            request, queryset, view, model_config
        )
        return self._apply_custom_sorting(queryset, model_config, request, view)

    def _get_model_config(
        self, view: Any
    ) -> dict[str, type[Grant] | type[Fundraise] | str]:
        if getattr(view, "is_grant_view", False):
            return {
                "model_class": Grant,
                "open_status": Grant.OPEN,
                "closed_status": Grant.CLOSED,
                "completed_status": Grant.COMPLETED,
            }
        return {
            "model_class": Fundraise,
            "open_status": Fundraise.OPEN,
            "closed_status": Fundraise.CLOSED,
            "completed_status": Fundraise.COMPLETED,
        }

    def _apply_include_ended_filter(
        self,
        request: Request,
        queryset: QuerySet,
        view: Any,
        model_config: dict[str, type[Grant] | type[Fundraise] | str],
    ) -> QuerySet:
        fundraise_status_filter_value = request.query_params.get(
            "fundraise_status", ""
        ).upper()
        include_ended_filter_value = request.query_params.get(
            "include_ended", "true"
        ).upper()
        should_apply_filter = (
            include_ended_filter_value == "TRUE"
            or fundraise_status_filter_value == "CLOSED"
        )
        if should_apply_filter:
            return queryset

        model_class = model_config["model_class"]
        open_status = model_config["open_status"]
        now = timezone.now()
        return queryset.exclude(
            unified_document__in=model_class.objects.filter(
                status=open_status, end_date__lt=now
            ).values_list("unified_document_id", flat=True)
        )

    def _apply_custom_sorting(
        self, queryset: QuerySet, model_config: dict, request: Request, view: Any
    ) -> QuerySet:
        """Apply custom sorting based on order value."""
        ordering_list = self.get_ordering(request, queryset, view)
        ordering = ordering_list[0].lstrip("-") if ordering_list else "newest"

        if ordering == "newest":
            return self._apply_newest_sorting(queryset, model_config)
        elif ordering == "best":
            return self._apply_best_sorting(queryset, model_config)
        elif ordering == "upvotes":
            return self._apply_upvotes_sorting(queryset, model_config)
        elif ordering == "most_applicants":
            return self._apply_most_applicants_sorting(queryset, model_config)
        elif ordering == "amount_raised":
            return self._apply_amount_raised_sorting(queryset, model_config)
        elif ordering == "featured":
            return self._apply_featured_sorting(queryset, model_config)
        else:
            # For any other ordering field, fall back to DRF's standard ordering
            return super().filter_queryset(request, queryset, view)

    def get_ordering(self, request: Request, queryset: QuerySet, view: Any):
        """Get ordering from request with DRF-compatible signature."""
        ordering_param = request.query_params.get(self.ordering_param, "")

        # Determine default ordering based on view type
        is_grant_view = getattr(view, "is_grant_view", False)
        default_ordering = "newest" if is_grant_view else "best"

        if ordering_param:
            fields = [field.strip() for field in ordering_param.split(",")]
            if fields:
                field = fields[0]
                field_name = field.lstrip("-")
                custom_fields = [
                    "newest",
                    "best",
                    "upvotes",
                    "most_applicants",
                    "amount_raised",
                    "featured",
                ]
                if field_name in custom_fields:
                    return [field]
                ordering_fields = getattr(view, "ordering_fields", None)
                if ordering_fields and field_name in ordering_fields:
                    return [field]
                return [default_ordering]
        return [default_ordering]

    def _apply_featured_sorting(
        self,
        queryset: QuerySet,
        model_config: dict[str, type[Grant] | type[Fundraise] | str],
    ) -> QuerySet:
        """Only the items moderators featured, in their order. Nothing else."""
        item_type = (
            FeaturedItem.RFP
            if model_config["model_class"] is Grant
            else FeaturedItem.PROPOSAL
        )
        featured_position = FeaturedItem.objects.filter(
            unified_document_id=OuterRef("unified_document_id"),
            item_type=item_type,
        ).values("position")[:1]
        return (
            queryset.annotate(featured_position=Subquery(featured_position))
            .filter(featured_position__isnull=False)
            .order_by("featured_position", "-created_date")
        )

    def _apply_newest_sorting(
        self,
        queryset: QuerySet,
        model_config: dict[str, type[Grant] | type[Fundraise] | str],
    ) -> QuerySet:
        return self._annotate_open_first(queryset, model_config).order_by(
            "sort_option", "-created_date"
        )

    def _annotate_open_first(
        self,
        queryset: QuerySet,
        model_config: dict[str, type[Grant] | type[Fundraise] | str],
    ) -> QuerySet:
        """Annotate ``sort_option``: 0 = open and not past ``end_date``,
        1 = open but past ``end_date``, 2 = closed or completed."""
        model_class = model_config["model_class"]
        open_status = model_config["open_status"]
        closed_statuses = [
            model_config["closed_status"],
            model_config["completed_status"],
        ]

        now = timezone.now()

        has_open_item = Exists(
            model_class.objects.filter(
                unified_document_id=OuterRef("unified_document_id"), status=open_status
            )
        )

        earliest_open_end_date = (
            model_class.objects.filter(
                unified_document_id=OuterRef("unified_document_id"), status=open_status
            )
            .values("end_date")
            .order_by("end_date")[:1]
        )

        latest_closed_end_date = (
            model_class.objects.filter(
                unified_document_id=OuterRef("unified_document_id"),
                status__in=closed_statuses,
            )
            .values("end_date")
            .order_by("-end_date")[:1]
        )

        return queryset.annotate(
            has_open=has_open_item,
            earliest_open_end_date=Subquery(
                earliest_open_end_date, output_field=DateTimeField()
            ),
            latest_closed_end_date=Subquery(
                latest_closed_end_date, output_field=DateTimeField()
            ),
            sort_option=Case(
                When(has_open=True, earliest_open_end_date__gte=now, then=Value(0)),
                When(has_open=True, earliest_open_end_date__isnull=True, then=Value(0)),
                When(has_open=True, earliest_open_end_date__lt=now, then=Value(1)),
                default=Value(2),
                output_field=IntegerField(),
            ),
        )

    def _apply_best_sorting(
        self,
        queryset: QuerySet,
        model_config: dict[str, type[Grant] | type[Fundraise] | str],
    ) -> QuerySet:
        """Rank proposals with ProposalRankingService (see its module docstring)."""
        return ProposalRankingService().order_posts(queryset)

    def _apply_upvotes_sorting(
        self,
        queryset: QuerySet,
        model_config: dict[str, type[Grant] | type[Fundraise] | str],
    ) -> QuerySet:
        """Use document_filter upvotes if available, otherwise fallback to post score"""
        queryset = queryset.annotate(
            upvotes=Coalesce(
                F("unified_document__document_filter__upvoted_all"), F("score"), 0
            )
        )
        if model_config["model_class"] == Grant:
            return self._annotate_open_first(queryset, model_config).order_by(
                "sort_option", "-upvotes", "-created_date"
            )
        return queryset.order_by("-upvotes", "-created_date")

    def _apply_most_applicants_sorting(
        self,
        queryset: QuerySet,
        model_config: dict[str, type[Grant] | type[Fundraise] | str],
    ) -> QuerySet:
        if model_config["model_class"] == Grant:
            # A correlated subquery keeps GROUP BY off the outer query, so the
            # open-first subqueries run once per post, not once per application.
            application_count = (
                GrantApplication.objects.with_approved_proposal()
                .filter(grant__unified_document_id=OuterRef("unified_document_id"))
                .order_by()
                .values("grant__unified_document_id")
                .annotate(total=Count("id"))
                .values("total")
            )
            return (
                self._annotate_open_first(queryset, model_config)
                .annotate(
                    application_count=Coalesce(
                        Subquery(application_count, output_field=IntegerField()),
                        0,
                    )
                )
                .order_by("sort_option", "-application_count", "-created_date")
            )
        else:
            return queryset.annotate(
                contributor_count=Count(
                    "unified_document__fundraises__purchases__user", distinct=True
                )
            ).order_by("-contributor_count", "-created_date")

    def _apply_amount_raised_sorting(
        self,
        queryset: QuerySet,
        model_config: dict[str, type[Grant] | type[Fundraise] | str],
    ) -> QuerySet:
        model_class = model_config["model_class"]
        if model_class == Grant:
            return (
                self._annotate_open_first(queryset, model_config)
                .annotate(amount_value=self._grant_usd_total())
                .order_by("sort_option", "-amount_value", "-created_date")
            )
        else:
            return queryset.annotate(
                amount_raised=Coalesce(
                    Sum(
                        F("unified_document__fundraises__escrow__amount_holding")
                        + F("unified_document__fundraises__escrow__amount_paid"),
                        output_field=DecimalField(max_digits=19, decimal_places=10),
                    ),
                    0,
                    output_field=DecimalField(max_digits=19, decimal_places=10),
                )
            ).order_by("-amount_raised", "-created_date")

    @staticmethod
    def _grant_usd_total() -> ExpressionWrapper:
        """USD total a grant card shows: grant amount + pool RSC (at the feed
        rate) + non-refunded DAF cents given to the pool."""
        try:
            rsc_to_usd = Decimal(str(RscExchangeRate.get_latest()))
        except AttributeError:
            # No exchange rate recorded: the RSC part counts as 0.
            rsc_to_usd = Decimal(0)

        document_id = OuterRef("unified_document_id")
        grant_usd = (
            Grant.objects.filter(unified_document_id=document_id)
            .order_by()
            .values("unified_document_id")
            .annotate(total=Sum("amount"))
            .values("total")
        )
        pool_rsc = (
            FundingPool.objects.filter(grant__unified_document_id=document_id)
            .order_by()
            .values("grant__unified_document_id")
            .annotate(total=Sum(F("amount_holding") + F("amount_distributed")))
            .values("total")
        )
        daf_cents = (
            UsdFundraiseContribution.objects.filter(
                funding_pool__grant__unified_document_id=document_id,
                is_refunded=False,
            )
            .order_by()
            .values("funding_pool__grant__unified_document_id")
            .annotate(total=Sum("amount_cents"))
            .values("total")
        )

        def part(subquery):
            return Coalesce(
                Subquery(subquery, output_field=USD_TOTAL_FIELD),
                Value(Decimal(0)),
                output_field=USD_TOTAL_FIELD,
            )

        rate = Value(rsc_to_usd, output_field=USD_TOTAL_FIELD)
        daf_usd = Cast(part(daf_cents), USD_TOTAL_FIELD) / Value(Decimal(100))
        return ExpressionWrapper(
            part(grant_usd) + part(pool_rsc) * rate + daf_usd,
            output_field=USD_TOTAL_FIELD,
        )


class JournalFeedOrderingFilter(FundOrderingFilter):
    """Order registered report journal cards by the requested feed ranking."""

    peer_review_score_ordering = "peer_review_score"

    def filter_queryset(
        self, request: Request, queryset: QuerySet, view: Any
    ) -> QuerySet:
        """Apply journal feed sorting without funding feed end-date filtering."""
        model_config = self._get_model_config(view)
        return self._apply_custom_sorting(queryset, model_config, request, view)

    def get_ordering(
        self, request: Request, queryset: QuerySet, view: Any
    ) -> list[str]:
        """Return allowed journal ordering, falling back to best."""
        ordering_param = request.query_params.get(self.ordering_param, "")
        default_ordering = "best"

        if ordering_param:
            fields = [field.strip() for field in ordering_param.split(",")]
            if fields:
                field = fields[0]
                field_name = field.lstrip("-")
                custom_fields = [
                    "newest",
                    "best",
                    self.peer_review_score_ordering,
                ]
                if field_name in custom_fields:
                    return [field]
        return [default_ordering]

    def _apply_custom_sorting(
        self, queryset: QuerySet, model_config: dict, request: Request, view: Any
    ) -> QuerySet:
        """Apply journal-specific sorting based on the requested order."""
        ordering_list = self.get_ordering(request, queryset, view)
        ordering = ordering_list[0].lstrip("-") if ordering_list else "best"

        if ordering == "newest":
            return self._apply_newest_sorting(queryset, model_config)
        if ordering == "best":
            return self._apply_best_sorting(queryset, model_config)
        if ordering == self.peer_review_score_ordering:
            return self._apply_peer_review_score_sorting(queryset)
        return self._apply_best_sorting(queryset, model_config)

    def _apply_newest_sorting(
        self,
        queryset: QuerySet,
        model_config: dict[str, type[Grant] | type[Fundraise] | str],
    ) -> QuerySet:
        """Sort reviewed reports by newest post and place unreviewed reports last."""
        return self._annotate_peer_review_presence(queryset).order_by(
            "-has_peer_reviews",
            "-created_date",
        )

    def _apply_best_sorting(
        self,
        queryset: QuerySet,
        model_config: dict[str, type[Grant] | type[Fundraise] | str],
    ) -> QuerySet:
        """Sort registered reports by source proposal peer review score."""
        return self._apply_peer_review_score_sorting(queryset)

    def _apply_peer_review_score_sorting(self, queryset: QuerySet) -> QuerySet:
        """Sort registered reports by source proposal average peer review score."""
        report_reviews = "journey__preregistration_post__unified_document__reviews"
        queryset = self._annotate_peer_review_presence(queryset).annotate(
            peer_review_score=Avg(
                f"{report_reviews}__score",
                filter=Q(
                    **{
                        f"{report_reviews}__is_removed": False,
                        f"{report_reviews}__is_assessed": True,
                    }
                ),
                output_field=FloatField(),
            )
        )
        return queryset.order_by(
            "-has_peer_reviews",
            F("peer_review_score").desc(nulls_last=True),
            "-created_date",
        )

    def _annotate_peer_review_presence(self, queryset: QuerySet) -> QuerySet:
        """Mark reports whose source proposal has an active peer review."""
        source_reviews = Review.objects.filter(
            unified_document_id=OuterRef(
                "journey__preregistration_post__unified_document_id"
            ),
            is_assessed=True,
        )
        return queryset.annotate(has_peer_reviews=Exists(source_reviews))
