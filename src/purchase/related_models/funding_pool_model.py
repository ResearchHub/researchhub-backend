from decimal import Decimal

from django.contrib.contenttypes.fields import GenericRelation
from django.db import models
from django.db.models import F, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce

from utils.models import DefaultModel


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
            .annotate(total=Sum(F("amount_cents") - F("refunded_cents")))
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
    amount_refunded = models.DecimalField(
        default=0,
        decimal_places=10,
        max_digits=19,
        db_comment="RSC returned from the pool to its contributors",
    )
    amount_matched = models.DecimalField(
        default=0,
        decimal_places=10,
        max_digits=19,
        db_comment="RSC a topic pool added when a round closed, not contributed here",
    )
    status = models.CharField(
        choices=STATUS_CHOICES,
        default=OPEN,
        max_length=32,
        db_comment="Whether the pool accepts contributions and distributions",
    )
    # Partner-reported lifetime donations, independent of allocatable balances.
    donate_gg_raised_usd = models.DecimalField(
        max_digits=19, decimal_places=6, default=0, editable=False
    )
    donate_gg_live = models.BooleanField(null=True, editable=False)
    donate_gg_checked_at = models.DateTimeField(null=True, editable=False)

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
            raised=Coalesce(
                Sum(F("amount_cents") - F("refunded_cents"), filter=in_pool), 0
            ),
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
        """Dollars (cents) given to this pool from donor-advised funds, net of
        dollars refunded to donors."""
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
        if self.status != self.OPEN or not self.grant.is_active():
            return False
        if self.grant.is_rfp:
            return True
        # A question may still be waiting for a moderator, or have been removed.
        document = self.grant.unified_document
        return document.is_approved and not document.is_removed

    @property
    def is_valid_for_distribution(self) -> bool:
        """Whether holdings can be distributed to proposal fundraises."""
        return self.status == self.OPEN
