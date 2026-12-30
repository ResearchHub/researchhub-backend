from decimal import Decimal

from django.db import models

from utils.models import DefaultModel


class StakingYieldRecord(DefaultModel):
    yield_amount = models.DecimalField(
        max_digits=19, decimal_places=8, default=Decimal(0)
    )
    user_snapshot = models.OneToOneField(
        "reputation.StakingUserSnapshot",
        on_delete=models.PROTECT,
        related_name="yield_record",
    )
    distribution = models.OneToOneField(
        "reputation.Distribution",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="staking_yield_record",
    )
    # Set when some or all of this day's yield was covered by a prepayment
    # instead of a distribution. `prepaid_amount` is the covered portion;
    # any rest is paid through `distribution`.
    prepayment = models.ForeignKey(
        "reputation.StakingYieldPrepayment",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="covered_yield_records",
    )
    prepaid_amount = models.DecimalField(
        max_digits=19, decimal_places=8, default=Decimal(0)
    )

    class Meta:
        app_label = "reputation"

    def __str__(self):
        return (
            f"StakingYieldRecord(user_snapshot={self.user_snapshot_id}, "
            f"yield={self.yield_amount})"
        )
