from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal
from typing import TYPE_CHECKING, TypedDict

from django.contrib.contenttypes.fields import GenericRelation
from django.db import models
from django.db.models import DecimalField, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Cast, Coalesce

from purchase.related_models.purchase_model import Purchase
from utils.models import DefaultModel

if TYPE_CHECKING:
    # Provides a hint to mypy that User is available in this module to avoid error
    from user.models import User

# Purchase.amount is stored as text; cast it before summing.
RSC_AMOUNT_FIELD = DecimalField(max_digits=19, decimal_places=10)


class FundingPoolContributor(TypedDict):
    user: User
    total_rsc: Decimal
    total_daf_usd_cents: int


class FundingPoolContributorsSummary(TypedDict):
    total: int
    top: list[FundingPoolContributor]


class FundingPoolQuerySet(models.QuerySet):
    def with_daf_totals(self):
        """Annotate DAF raised / distributed cents so list endpoints serialize
        the pool's DAF fields without a query per pool."""
        from purchase.related_models.usd_fundraise_contribution_model import (
            UsdFundraiseContribution,
        )

        raised = (
            UsdFundraiseContribution.objects.filter(
                funding_pool_id=OuterRef("pk"), is_refunded=False
            )
            .values("funding_pool_id")
            .annotate(total=Sum("amount_cents"))
            .values("total")
        )
        distributed = (
            UsdFundraiseContribution.objects.filter(
                source_contribution__funding_pool_id=OuterRef("pk"),
                is_refunded=False,
            )
            .values("source_contribution__funding_pool_id")
            .annotate(total=Sum("amount_cents"))
            .values("total")
        )
        return self.annotate(
            annotated_daf_raised_cents=Coalesce(Subquery(raised), 0),
            annotated_daf_distributed_cents=Coalesce(Subquery(distributed), 0),
        )


class FundingPool(DefaultModel):
    """Community contribution pot attached to a Grant (RFP).

    Contributors deposit RSC into the pool; the grant creator distributes
    holdings to proposal fundraises. One pool per grant.
    """

    OPEN = "OPEN"
    CLOSED = "CLOSED"
    STATUS_CHOICES = (
        (OPEN, OPEN),
        (CLOSED, CLOSED),
    )

    grant = models.OneToOneField(
        "purchase.Grant",
        on_delete=models.CASCADE,
        related_name="funding_pool",
        db_comment="Grant this pool belongs to (one pool per grant)",
    )
    created_by = models.ForeignKey(
        "user.User",
        on_delete=models.CASCADE,
        related_name="funding_pools",
        db_comment="Grant creator at pool creation time",
    )
    amount_holding = models.DecimalField(
        default=0,
        decimal_places=10,
        max_digits=19,
        db_comment="RSC currently held in the pool and available to distribute",
    )
    amount_distributed = models.DecimalField(
        default=0,
        decimal_places=10,
        max_digits=19,
        db_comment="RSC distributed from the pool into proposal fundraises",
    )
    status = models.CharField(
        choices=STATUS_CHOICES,
        default=OPEN,
        max_length=32,
        db_comment="Whether the pool accepts contributions and distributions",
    )
    purchases = GenericRelation(
        "purchase.Purchase",
        object_id_field="object_id",
        content_type_field="content_type",
        related_query_name="funding_pool",
    )

    objects = FundingPoolQuerySet.as_manager()

    class Meta:
        indexes = [
            models.Index(fields=["status"], name="purchase_fu_status_pool_idx"),
        ]

    def __str__(self):
        return f"FundingPool(grant={self.grant_id}, holding={self.amount_holding})"

    @property
    def amount_raised(self) -> Decimal:
        """Total RSC ever contributed: holding + distributed."""
        return self.amount_holding + self.amount_distributed

    def get_contributors_summary(self) -> FundingPoolContributorsSummary:
        """Rank every contributor by total given, largest first.

        RSC gifts and DAF (dollar) gifts are merged per user and ranked by
        their combined USD value (RSC at today's rate, DAF at face value).
        """
        return get_contributors_summaries([self.id])[self.id]

    @property
    def accepts_daf(self) -> bool:
        """Whether donors can give from a donor-advised fund (Endaoment)."""
        from purchase.related_models.grant_model import Grant

        grant = self.grant
        return bool(grant.accepts_daf) and grant.funding_mechanism != Grant.AWARD

    def _daf_totals(self) -> tuple[int, int]:
        """(raised, distributed) DAF cents, from annotations when present,
        else one query (cached on the instance)."""
        raised = getattr(self, "annotated_daf_raised_cents", None)
        distributed = getattr(self, "annotated_daf_distributed_cents", None)
        if raised is not None and distributed is not None:
            return int(raised), int(distributed)

        cached = getattr(self, "_daf_totals_cache", None)
        if cached is not None:
            return cached

        from purchase.related_models.usd_fundraise_contribution_model import (
            UsdFundraiseContribution,
        )

        in_pool = Q(funding_pool_id=self.id)
        allocated_from_pool = Q(source_contribution__funding_pool_id=self.id)
        totals = UsdFundraiseContribution.objects.filter(
            in_pool | allocated_from_pool,
            is_refunded=False,
        ).aggregate(
            raised=Coalesce(Sum("amount_cents", filter=in_pool), 0),
            distributed=Coalesce(Sum("amount_cents", filter=allocated_from_pool), 0),
        )
        self._daf_totals_cache = (totals["raised"], totals["distributed"])
        return self._daf_totals_cache

    def refresh_from_db(self, *args, **kwargs):
        self.__dict__.pop("_daf_totals_cache", None)
        self.__dict__.pop("annotated_daf_raised_cents", None)
        self.__dict__.pop("annotated_daf_distributed_cents", None)
        super().refresh_from_db(*args, **kwargs)

    def daf_raised_cents(self) -> int:
        """Dollars (cents) given to this pool from donor-advised funds."""
        return self._daf_totals()[0]

    def daf_distributed_cents(self) -> int:
        """Dollars (cents) of this pool's DAF gifts allocated to proposals.
        Allocations on closed proposals are refunded, so they drop out and the
        dollars return to the pool."""
        return self._daf_totals()[1]

    def daf_holding_cents(self) -> int:
        """Dollars (cents) of DAF gifts still available to allocate."""
        return self.daf_raised_cents() - self.daf_distributed_cents()

    @property
    def is_valid_for_contribution(self) -> bool:
        """Whether the pool currently accepts contributions."""
        return self.status == self.OPEN and self.grant.is_active()

    @property
    def is_valid_for_distribution(self) -> bool:
        """Whether holdings can be distributed to proposal fundraises."""
        return self.status == self.OPEN


def get_contributors_summaries(
    pool_ids: Iterable[int], limit: int | None = None
) -> dict[int, FundingPoolContributorsSummary]:
    """`FundingPool.get_contributors_summary` for many pools at once.

    It takes the same few queries however many pools are asked for, so a list
    of pools can show each one's contributors. `total` counts every
    contributor; `top` keeps the first `limit` of them, or all when None.
    """
    from django.contrib.contenttypes.models import ContentType

    from purchase.related_models.usd_fundraise_contribution_model import (
        UsdFundraiseContribution,
    )
    from user.models import User

    pool_ids = list(dict.fromkeys(pool_ids))
    if not pool_ids:
        return {}

    # RSC given per pool and user, largest first within each pool.
    rsc_by_pool: dict[int, dict[int, Decimal]] = defaultdict(dict)
    for row in (
        Purchase.objects.filter(
            content_type=ContentType.objects.get_for_model(FundingPool),
            object_id__in=pool_ids,
            purchase_type=Purchase.FUNDING_POOL_CONTRIBUTION,
            paid_status=Purchase.PAID,
        )
        .values("object_id", "user_id")
        .annotate(total_rsc=Sum(Cast("amount", RSC_AMOUNT_FIELD)))
        .order_by("object_id", "-total_rsc")
    ):
        rsc_by_pool[row["object_id"]][row["user_id"]] = row["total_rsc"]

    # DAF dollars (in cents) given per pool and user.
    daf_cents_by_pool: dict[int, dict[int, int]] = defaultdict(dict)
    for pool_id, user_id, total in (
        UsdFundraiseContribution.objects.not_refunded()
        .filter(funding_pool_id__in=pool_ids)
        .values("funding_pool_id", "user_id")
        .annotate(total=Sum("amount_cents"))
        .values_list("funding_pool_id", "user_id", "total")
    ):
        daf_cents_by_pool[pool_id][user_id] = total

    usd_per_rsc = _usd_per_rsc() if daf_cents_by_pool else 0.0
    ranked = {
        pool_id: _rank_contributors(
            rsc_by_pool.get(pool_id, {}),
            daf_cents_by_pool.get(pool_id, {}),
            usd_per_rsc,
        )
        for pool_id in pool_ids
    }
    # With the author profile and the verification behind its badge, so
    # writing a contributor out takes no query of its own.
    users = User.objects.select_related("author_profile", "userverification").in_bulk(
        {user_id for user_ids in ranked.values() for user_id in user_ids[:limit]}
    )
    return {
        pool_id: {
            "total": len(user_ids),
            "top": [
                {
                    "user": users[user_id],
                    "total_rsc": rsc_by_pool.get(pool_id, {}).get(user_id, Decimal(0)),
                    "total_daf_usd_cents": daf_cents_by_pool.get(pool_id, {}).get(
                        user_id, 0
                    ),
                }
                for user_id in user_ids[:limit]
            ],
        }
        for pool_id, user_ids in ranked.items()
    }


def _rank_contributors(
    rsc_by_user: dict[int, Decimal],
    daf_cents_by_user: dict[int, int],
    usd_per_rsc: float,
) -> list[int]:
    """One pool's contributors' user ids, largest gift first.

    Without DAF gifts the RSC totals keep the database's order. With them,
    each user ranks by their RSC at `usd_per_rsc` plus their DAF dollars.
    """
    if not daf_cents_by_user:
        return list(rsc_by_user)
    return sorted(
        set(rsc_by_user) | set(daf_cents_by_user),
        key=lambda user_id: (
            float(rsc_by_user.get(user_id, 0)) * usd_per_rsc
            + daf_cents_by_user.get(user_id, 0) / 100
        ),
        reverse=True,
    )


def _usd_per_rsc() -> float:
    """Today's RSC price in USD, or 0 when no rate has been recorded."""
    from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate

    try:
        return float(RscExchangeRate.get_latest())
    except AttributeError:
        return 0.0
