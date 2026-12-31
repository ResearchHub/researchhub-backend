from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.fields import GenericRelation
from django.db import models
from django.db.models import Sum
from django.db.models.functions import Coalesce

from purchase.related_models.constants.currency import ETHER, RSC, USD
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from utils.models import DefaultModel

if TYPE_CHECKING:
    from user.models import User


@dataclass
class FundraiseContributionEvent:
    """
    Represents a single contribution to a fundraise, including the amount,
    currency, and date of the contribution.
    """

    amount: float
    currency: str
    date: datetime


@dataclass
class FundraiseContributorSummary:
    """
    Summary of a single contributor to a fundraise, including USD and RSC totals
    and a list of individual contributions.
    """

    user: User
    total_rsc: float
    """
    The total amount of RSC contributed by the user.
    """
    total_rsc_usd_snapshot: float
    """
    The USD value of the RSC contributions, captured at the time
    of each contribution using the RSC-to-USD exchange rate.
    """
    total_usd: float
    """
    The total amount of USD contributed by the user.
    This does not include the cost basis of any RSC contributions.
    """
    contributions: list[FundraiseContributionEvent]


@dataclass
class FundraiseContributorsSummary:
    """
    Summary of contributors to a fundraise, including the total number of contributors.
    """

    total: int
    top: list[FundraiseContributorSummary]


def get_default_expiration_date():
    now = datetime.now(UTC)
    date = now + timedelta(days=30)
    return date


class Fundraise(DefaultModel):
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    COMPLETED = "COMPLETED"
    status_choices = (
        (OPEN, OPEN),
        (CLOSED, CLOSED),
        (COMPLETED, COMPLETED),
    )

    created_by = models.ForeignKey(
        "user.User", on_delete=models.CASCADE, related_name="fundraises"
    )
    unified_document = models.ForeignKey(
        "researchhub_document.ResearchhubUnifiedDocument",
        on_delete=models.CASCADE,
        related_name="fundraises",
    )
    escrow = models.ForeignKey(
        "reputation.Escrow",
        blank=True,
        null=True,
        on_delete=models.CASCADE,
        related_name="fundraises",
    )
    purchases = GenericRelation(
        "purchase.Purchase",
        object_id_field="object_id",
        content_type_field="content_type",
        related_query_name="fundraise",
    )
    status = models.CharField(choices=status_choices, default=OPEN, max_length=32)

    # value fields
    goal_amount = models.DecimalField(default=0, decimal_places=10, max_digits=19)
    goal_currency = models.CharField(max_length=16, default=USD)

    # time fields
    start_date = models.DateTimeField(auto_now_add=True)
    end_date = models.DateTimeField(
        blank=True,
        null=True,
        # default expiration to 30 days from now
        default=get_default_expiration_date,
    )

    class Meta:
        indexes = [
            models.Index(fields=["status"]),
            models.Index(fields=["end_date"]),
        ]

    def has_received_funding(self) -> bool:
        """Return whether the fundraise has non-refunded RSC or USD funding."""
        if self.escrow is not None:
            funded_rsc = self.escrow.amount_holding + self.escrow.amount_paid
            if funded_rsc > 0:
                return True

        funded_usd_contributions = getattr(
            self,
            "prefetched_eligible_usd_contributions",
            None,
        )
        if funded_usd_contributions is not None:
            return bool(funded_usd_contributions)

        return self.usd_contributions.filter(
            amount_cents__gt=0,
            is_refunded=False,
        ).exists()

    def is_expired(self):
        if self.end_date:
            return self.end_date < datetime.now(UTC)
        return False

    def get_usd_contributors(self):
        """Returns USD contributions with user data."""
        return self.usd_contributions.select_related("user")

    def get_contributors_summary(self) -> FundraiseContributorsSummary:
        """
        Aggregate contributor totals across both RSC and USD contributions
        which can be used for serialization, for example.
        """
        rsc_contributions = getattr(self, "prefetched_purchases", None)
        if rsc_contributions is None:
            rsc_contributions = self.purchases.select_related(
                "user__author_profile", "user__userverification"
            ).order_by("-created_date")

        usd_contributions = getattr(self, "prefetched_usd_contributions", None)
        if usd_contributions is None:
            usd_contributions = (
                self.usd_contributions.select_related(
                    "user__author_profile", "user__userverification"
                )
                .filter(is_refunded=False)
                .order_by("-created_date")
            )

        rsc_contributions = list(rsc_contributions)
        usd_contributions = list(usd_contributions)

        # One rate read per summary, not one per contribution and contributor:
        # each read is a cache round trip, and a feed page sums many of these.
        usd_per_rsc = None

        def rsc_to_usd(amount):
            nonlocal usd_per_rsc
            if usd_per_rsc is None:
                usd_per_rsc = RscExchangeRate.get_latest()
            return amount * usd_per_rsc

        user_data = {}
        for contribution in rsc_contributions + usd_contributions:
            user_id = contribution.user_id
            if user_id not in user_data:
                user_data[user_id] = {
                    "user": contribution.user,
                    "total_rsc": 0,
                    "total_rsc_usd_snapshot": 0,
                    "total_usd": 0,
                    "contributions": [],
                }

        for contribution in rsc_contributions:
            amount = float(contribution.amount)
            if contribution.rsc_usd_rate is not None:
                usd_value = amount * contribution.rsc_usd_rate
            else:
                usd_value = rsc_to_usd(amount)
            user_data[contribution.user_id]["total_rsc"] += amount
            user_data[contribution.user_id]["total_rsc_usd_snapshot"] += usd_value
            user_data[contribution.user_id]["contributions"].append(
                FundraiseContributionEvent(
                    amount=amount,
                    currency=RSC,
                    date=contribution.created_date,
                )
            )

        for contribution in usd_contributions:
            amount = contribution.amount_cents / 100.0
            user_data[contribution.user_id]["total_usd"] += amount
            user_data[contribution.user_id]["contributions"].append(
                FundraiseContributionEvent(
                    amount=amount,
                    currency=USD,
                    date=contribution.created_date,
                )
            )

        result = [
            FundraiseContributorSummary(
                user=data["user"],
                total_rsc=data["total_rsc"],
                total_usd=data["total_usd"],
                total_rsc_usd_snapshot=data["total_rsc_usd_snapshot"],
                contributions=sorted(
                    data["contributions"],
                    key=lambda x: x.date,
                    reverse=True,
                ),
            )
            for data in user_data.values()
        ]

        result = sorted(
            result,
            key=lambda x: x.total_usd + rsc_to_usd(x.total_rsc),
            reverse=True,
        )

        return FundraiseContributorsSummary(
            total=len(user_data),
            top=result,
        )

    def get_amount_raised(self, currency=USD):
        """
        Get the net amount raised from both RSC (via escrow) and USD contributions.
        RSC amounts are calculated from escrow holdings. USD amounts are calculated
        live from UsdFundraiseContribution records.

        The returned value is a float for existing API callers. Goal decisions
        use has_met_goal, which compares the Decimal total.
        """
        rsc_amount, usd_from_contributions = self._contribution_totals()

        if currency == USD:
            return float(self._usd_total(rsc_amount, usd_from_contributions))

        if currency == RSC:
            return float(self._rsc_total(rsc_amount, usd_from_contributions))

        if currency == ETHER:
            return self._eth_total(rsc_amount, usd_from_contributions)

        raise ValueError("Invalid currency")

    def has_met_goal(self) -> bool:
        """Return whether the USD raised total is at least the USD goal."""
        rsc_amount, usd_from_contributions = self._contribution_totals()
        return self._usd_total(rsc_amount, usd_from_contributions) >= self.goal_amount

    def _contribution_totals(self) -> tuple[Decimal, Decimal]:
        """Return escrow RSC and non-refunded USD contributions."""
        rsc_amount = Decimal(0)
        if self.escrow:
            rsc_amount = self.escrow.amount_holding + self.escrow.amount_paid

        annotated_usd_cents = getattr(self, "annotated_usd_contributions_cents", None)
        prefetched = getattr(self, "prefetched_usd_contributions", None)
        if annotated_usd_cents is None and prefetched is not None:
            annotated_usd_cents = sum(c.amount_cents for c in prefetched)
        if annotated_usd_cents is None:
            annotated_usd_cents = self.usd_contributions.filter(
                is_refunded=False
            ).aggregate(total=Coalesce(Sum("amount_cents"), 0))["total"]
        return rsc_amount, Decimal(annotated_usd_cents) / Decimal(100)

    def _usd_per_rsc(self) -> Decimal:
        """Convert the stored float rate once, then keep later math in Decimal."""
        return Decimal(str(RscExchangeRate.get_latest()))

    def _usd_total(
        self, rsc_amount: Decimal, usd_from_contributions: Decimal
    ) -> Decimal:
        usd_from_rsc = Decimal(0)
        if rsc_amount > 0:
            usd_from_rsc = rsc_amount * self._usd_per_rsc()
        return usd_from_rsc + usd_from_contributions

    def _rsc_total(
        self, rsc_amount: Decimal, usd_from_contributions: Decimal
    ) -> Decimal:
        rsc_from_usd = Decimal(0)
        if usd_from_contributions > 0:
            rsc_from_usd = usd_from_contributions / self._usd_per_rsc()
        return rsc_amount + rsc_from_usd

    def _eth_total(self, rsc_amount: Decimal, usd_from_contributions: Decimal) -> float:
        eth_from_rsc = (
            RscExchangeRate.rsc_to_eth(float(rsc_amount)) if rsc_amount > 0 else 0
        )
        rsc_from_usd = (
            usd_from_contributions / self._usd_per_rsc()
            if usd_from_contributions > 0
            else Decimal(0)
        )
        eth_from_usd = (
            RscExchangeRate.rsc_to_eth(float(rsc_from_usd)) if rsc_from_usd > 0 else 0
        )
        return eth_from_rsc + eth_from_usd

    def get_raised_totals(self) -> dict[str, float]:
        """Return RSC and USD raised from one USD-contribution total.

        A missing exchange rate keeps the escrow RSC and skips converting
        that RSC into USD.
        """
        rsc_amount, usd_from_contributions = self._contribution_totals()
        try:
            usd_total = self._usd_total(rsc_amount, usd_from_contributions)
            rsc_total = self._rsc_total(rsc_amount, usd_from_contributions)
        except AttributeError:
            usd_total = usd_from_contributions
            rsc_total = rsc_amount

        return {"usd": float(usd_total), "rsc": float(rsc_total)}

    def get_recipient(self):
        """
        Get the appropriate recipient for fundraise funds.
        If the fundraise is linked to a nonprofit, return the Endaoment account.
        Otherwise, return the original creator.
        """
        # Import inside method to avoid circular imports
        from organizations.models import NonprofitFundraiseLink

        nonprofit_link = NonprofitFundraiseLink.objects.filter(fundraise=self).first()

        if nonprofit_link:
            if not settings.ENDAOMENT_ACCOUNT_ID:
                raise ValueError(
                    "Fundraise is linked to a nonprofit but "
                    "ENDAOMENT_ACCOUNT_ID is not configured"
                )

            user_model = get_user_model()
            return user_model.objects.get(id=settings.ENDAOMENT_ACCOUNT_ID)

        return self.created_by

    def get_nonprofit_org(self):
        """
        Return the nonprofit org if the fundraise is linked, otherwise None.
        """
        # Avoid circular imports
        from organizations.models import NonprofitFundraiseLink

        nonprofit_link = (
            NonprofitFundraiseLink.objects.select_related("nonprofit")
            .filter(fundraise=self)
            .first()
        )
        if nonprofit_link and nonprofit_link.nonprofit:
            return nonprofit_link.nonprofit
        return None

    def payout_funds(self):
        if not self.created_by:
            return

        # escrow.payout() expects a Decimal object
        recipient = self.get_recipient()

        # Only payout RSC held in escrow - USD contributions are paid out separately
        payout_amount = self.escrow.amount_holding

        did_payout = self.escrow.payout(
            recipient=recipient,
            payout_amount=payout_amount,
        )

        return did_payout
