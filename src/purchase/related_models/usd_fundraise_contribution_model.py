from django.db import models
from django.db.models import Sum
from django.db.models.functions import Coalesce

from utils.models import DefaultModel


class UsdFundraiseContributionQuerySet(models.QuerySet):
    """QuerySet for UsdFundraiseContribution with chainable filters."""

    def for_user(self, user_id: int):
        """Filter contributions by user."""
        return self.filter(user_id=user_id)

    def exclude_user(self, user_id: int):
        """Exclude contributions by user."""
        return self.exclude(user_id=user_id)

    def not_refunded(self):
        """Filter for non-refunded contributions."""
        return self.filter(is_refunded=False)

    def for_fundraises(self, fundraise_ids: list[int]):
        """Filter by fundraise IDs."""
        return self.filter(fundraise_id__in=fundraise_ids)

    def pool_gifts(self):
        """DAF gifts made to a funding pool (no proposal yet)."""
        return self.filter(funding_pool__isnull=False)

    def allocations(self):
        """Proposal rows allocated from a pool gift."""
        return self.filter(source_contribution__isnull=False)

    def direct(self):
        """Contributions a donor made directly to a proposal."""
        return self.filter(funding_pool__isnull=True, source_contribution__isnull=True)

    def sum_cents(self) -> int:
        """Return sum of amount_cents."""
        return self.aggregate(total=Coalesce(Sum("amount_cents"), 0))["total"]


class UsdFundraiseContribution(DefaultModel):
    """
    Tracks USD (Endaoment donor-advised fund) contributions.

    Three kinds of rows:
    - direct: a donor gives to a proposal (``fundraise`` set).
    - pool gift: a donor gives to a funding pool (``funding_pool`` set).
    - allocation: part of a pool gift allocated to a proposal (``fundraise``
      and ``source_contribution`` set).
    """

    objects = UsdFundraiseContributionQuerySet.as_manager()

    class Status(models.TextChoices):
        SUBMITTED = "SUBMITTED", "SUBMITTED"
        CANCELLED = "CANCELLED", "CANCELLED"
        RETURNED_TO_POOL = "RETURNED_TO_POOL", "RETURNED_TO_POOL"

    user = models.ForeignKey(
        "user.User",
        on_delete=models.CASCADE,
        related_name="usd_fundraise_contributions",
    )
    fundraise = models.ForeignKey(
        "purchase.Fundraise",
        on_delete=models.CASCADE,
        related_name="usd_contributions",
        null=True,
        blank=True,
    )
    funding_pool = models.ForeignKey(
        "purchase.FundingPool",
        on_delete=models.CASCADE,
        related_name="daf_contributions",
        null=True,
        blank=True,
        db_comment="Funding pool this DAF gift was made to (pool gifts only)",
    )
    source_contribution = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        related_name="allocations",
        null=True,
        blank=True,
        db_comment="Pool gift this allocation was drawn from (allocations only)",
    )
    distributed_by = models.ForeignKey(
        "user.User",
        on_delete=models.SET_NULL,
        related_name="usd_contributions_distributed",
        null=True,
        blank=True,
        db_comment="RFP creator or moderator who allocated it (allocations only)",
    )
    amount_cents = models.IntegerField(help_text="Contribution amount in cents")
    fee_cents = models.IntegerField(default=0, help_text="9% fee in cents")
    is_refunded = models.BooleanField(default=False)
    refunded_cents = models.IntegerField(
        default=0,
        db_comment=(
            "Unallocated cents of a pool gift returned to the donor when the "
            "pool was refunded (pool gifts only)"
        ),
    )
    status = models.CharField(
        choices=Status.choices,
        default=Status.SUBMITTED,
        max_length=32,
        help_text="Processual status of the contribution",
    )
    origin_fund_id = models.CharField(
        max_length=255,
        help_text="Origin fund (DAF) ID in Endaoment",
    )
    destination_org_id = models.CharField(
        max_length=255,
        help_text="Intended destination organization ID in Endaoment",
    )
    endaoment_transfer_id = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Endaoment grant transfer ID (external ID)",
    )

    class Meta:
        indexes = [
            models.Index(fields=["fundraise"]),
            models.Index(fields=["user"]),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(fundraise__isnull=False, funding_pool__isnull=True)
                    | models.Q(fundraise__isnull=True, funding_pool__isnull=False)
                ),
                name="usd_contribution_fundraise_xor_funding_pool",
            ),
        ]

    def mark_refunded(self) -> None:
        """
        Mark the contribution as refunded. `is_refunded` and the final status
        always move together. A pool allocation goes back to its funding pool
        (RETURNED_TO_POOL); any other contribution is refunded to the donor
        externally via Endaoment (CANCELLED). Either way it is final and is not
        reversed if the fundraise is reopened.
        """
        self.is_refunded = True
        self.status = (
            self.Status.RETURNED_TO_POOL
            if self.source_contribution_id
            else self.Status.CANCELLED
        )
        self.save(update_fields=["is_refunded", "status", "updated_date"])
