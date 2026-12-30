from decimal import Decimal

from django.db import models

from utils.models import DefaultModel


class StakingYieldPrepayment(DefaultModel):
    """Staking yield paid to a user ahead of time.

    The daily yield distribution draws down `remaining_amount` instead of
    paying the user, until it reaches zero. Normal payouts then resume, so
    the user is paid exactly what they earn, just earlier.
    """

    user = models.ForeignKey(
        "user.User",
        on_delete=models.PROTECT,
        related_name="staking_yield_prepayments",
    )
    amount = models.DecimalField(max_digits=19, decimal_places=8)
    remaining_amount = models.DecimalField(max_digits=19, decimal_places=8)
    distribution = models.OneToOneField(
        "reputation.Distribution",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="staking_yield_prepayment",
    )
    created_by = models.ForeignKey(
        "user.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    note = models.TextField(blank=True, default="")

    class Meta:
        app_label = "reputation"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gt=Decimal(0)),
                name="staking_prepayment_amount_positive",
            ),
            models.CheckConstraint(
                condition=models.Q(remaining_amount__gte=Decimal(0))
                & models.Q(remaining_amount__lte=models.F("amount")),
                name="staking_prepayment_remaining_in_range",
            ),
        ]

    def __str__(self):
        return (
            f"StakingYieldPrepayment(user={self.user_id}, amount={self.amount}, "
            f"remaining={self.remaining_amount})"
        )
