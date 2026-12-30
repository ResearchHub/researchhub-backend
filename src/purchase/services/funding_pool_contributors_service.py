"""Service that ranks the people who gave to funding pools."""

from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal
from typing import TypedDict

from django.contrib.contenttypes.models import ContentType
from django.db.models import Sum
from django.db.models.functions import Cast

from purchase.models import (
    FundingPool,
    Purchase,
    RscExchangeRate,
    UsdFundraiseContribution,
)
from purchase.related_models.purchase_model import DECIMAL_FIELD
from user.models import User


class FundingPoolContributor(TypedDict):
    user: User
    total_rsc: Decimal
    total_daf_usd_cents: int


class FundingPoolContributorsSummary(TypedDict):
    total: int
    top: list[FundingPoolContributor]


class FundingPoolContributorsService:
    """Ranks each pool's contributors by total given, largest first.

    RSC gifts and DAF (dollar) gifts are merged per user and ranked by their
    combined USD value: RSC at today's rate, DAF at face value. People who
    deleted their account are neither listed nor counted; their gifts stay in
    the pool's totals.
    """

    def get_summary(self, pool_id: int) -> FundingPoolContributorsSummary:
        """Every contributor to one pool, and how many there are."""
        return self.get_summaries([pool_id])[pool_id]

    def get_summaries(
        self, pool_ids: Iterable[int], limit: int | None = None
    ) -> dict[int, FundingPoolContributorsSummary]:
        """Many pools' contributors, in the same few queries however many pools
        are asked for. `total` counts a pool's contributors; `top` keeps the
        first `limit` of them, or all when None."""
        pool_ids = list(dict.fromkeys(pool_ids))
        if not pool_ids:
            return {}

        rsc_by_pool = self._rsc_by_pool(pool_ids)
        daf_cents_by_pool = self._daf_cents_by_pool(pool_ids)
        usd_per_rsc = self._usd_per_rsc() if daf_cents_by_pool else 0.0
        ranked = {
            pool_id: self._rank(
                rsc_by_pool.get(pool_id, {}),
                daf_cents_by_pool.get(pool_id, {}),
                usd_per_rsc,
            )
            for pool_id in pool_ids
        }
        listed_ids = {
            user_id for user_ids in ranked.values() for user_id in user_ids[:limit]
        }
        # With the author profile and the verification behind its badge, so
        # writing a contributor out takes no query of its own.
        users = User.objects.select_related(
            "author_profile", "userverification"
        ).in_bulk(listed_ids)
        return {
            pool_id: {
                "total": len(user_ids),
                "top": [
                    {
                        "user": users[user_id],
                        "total_rsc": rsc_by_pool.get(pool_id, {}).get(
                            user_id, Decimal(0)
                        ),
                        "total_daf_usd_cents": daf_cents_by_pool.get(pool_id, {}).get(
                            user_id, 0
                        ),
                    }
                    for user_id in user_ids[:limit]
                    # Skips anyone who deleted their account after the sums.
                    if user_id in users
                ],
            }
            for pool_id, user_ids in ranked.items()
        }

    @staticmethod
    def _rsc_by_pool(pool_ids: list[int]) -> dict[int, dict[int, Decimal]]:
        """RSC given per pool and user, largest first within each pool."""
        rsc_by_pool: dict[int, dict[int, Decimal]] = defaultdict(dict)
        for row in (
            Purchase.objects.filter(
                content_type=ContentType.objects.get_for_model(FundingPool),
                object_id__in=pool_ids,
                purchase_type=Purchase.FUNDING_POOL_CONTRIBUTION,
                paid_status=Purchase.PAID,
                user__is_removed=False,
            )
            .values("object_id", "user_id")
            # Purchase.amount is stored as text; cast it before summing.
            .annotate(total_rsc=Sum(Cast("amount", DECIMAL_FIELD)))
            .order_by("object_id", "-total_rsc")
        ):
            rsc_by_pool[row["object_id"]][row["user_id"]] = row["total_rsc"]
        return rsc_by_pool

    @staticmethod
    def _daf_cents_by_pool(pool_ids: list[int]) -> dict[int, dict[int, int]]:
        """DAF dollars (in cents) given per pool and user."""
        daf_cents_by_pool: dict[int, dict[int, int]] = defaultdict(dict)
        for pool_id, user_id, total in (
            UsdFundraiseContribution.objects.not_refunded()
            .filter(funding_pool_id__in=pool_ids, user__is_removed=False)
            .values("funding_pool_id", "user_id")
            .annotate(total=Sum("amount_cents"))
            .values_list("funding_pool_id", "user_id", "total")
        ):
            daf_cents_by_pool[pool_id][user_id] = total
        return daf_cents_by_pool

    @staticmethod
    def _rank(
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

    @staticmethod
    def _usd_per_rsc() -> float:
        """Today's RSC price in USD, or 0 when no rate has been recorded."""
        try:
            return float(RscExchangeRate.get_latest())
        except AttributeError:
            return 0.0
