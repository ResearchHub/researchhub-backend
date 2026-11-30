import logging
import time
from datetime import date, timedelta
from decimal import ROUND_DOWN, Decimal

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from purchase.related_models.balance_model import Balance
from reputation.distributions import create_staking_yield_distribution
from reputation.distributor import Distributor
from reputation.related_models.staking_global_snapshot import StakingGlobalSnapshot
from reputation.related_models.staking_yield_prepayment import StakingYieldPrepayment
from reputation.services.staking_yield_service import QUANTIZE_8, StakingYieldService

logger = logging.getLogger(__name__)


class StakingYieldPrepaymentError(Exception):
    pass


class StakingYieldPrepaymentService:
    """Pay a user's staking yield ahead of time.

    The prepaid amount is drawn down by the daily yield distribution
    (`StakingYieldService.apply_prepayment`), so the user receives no further
    payouts until their earned yield catches up with what was prepaid.
    """

    @staticmethod
    def estimate_yield(user, days: int, start_date: date | None = None) -> Decimal:
        """Estimate the yield `user` will earn over the next `days` accrual days.

        Holds everyone else's weighted stake at its value in the latest
        snapshot and the user's balance at its current lots, but steps the
        user's age multiplier forward day by day. The real figure will drift
        as balances and the pool change; the drawdown absorbs that drift.
        """
        if days <= 0:
            raise StakingYieldPrepaymentError("days must be positive")

        latest = StakingGlobalSnapshot.load()
        if latest is None:
            raise StakingYieldPrepaymentError("No staking snapshot exists yet")

        user_in_latest = latest.user_snapshots.filter(user=user).first()
        others_weighted_stake = latest.total_weighted_stake - (
            user_in_latest.weighted_stake if user_in_latest else Decimal(0)
        )

        lots = user.get_yield_eligible_balance_lots_lifo()
        opt_in_date = (
            user.staking_opted_in_date.date() if user.staking_opted_in_date else None
        )
        start_date = start_date or timezone.now().date()

        total = Decimal(0)
        for offset in range(days):
            accrual_date = start_date + timedelta(days=offset)
            position = StakingYieldService.calculate_staking_position(
                lots, opt_in_date, accrual_date
            )
            total += StakingYieldService.compute_daily_yield_from_pool_share(
                position.weighted_stake,
                others_weighted_stake + position.weighted_stake,
                accrual_date,
            )
        return total.quantize(QUANTIZE_8, rounding=ROUND_DOWN)

    @staticmethod
    def create_prepayment(
        user, amount: Decimal, created_by=None, note: str = ""
    ) -> StakingYieldPrepayment:
        """Pay `amount` of yield to `user` now, as locked funding credit.

        Refuses if the user can't earn yield or still has an unused
        prepayment, so at most one prepayment is being drawn down at a time.
        """
        amount = Decimal(amount).quantize(QUANTIZE_8, rounding=ROUND_DOWN)
        if amount <= 0:
            raise StakingYieldPrepaymentError("amount must be positive")

        User = get_user_model()  # noqa: N806
        with transaction.atomic():
            # Lock the user so two prepayments can't be created concurrently.
            user = User.objects.select_for_update().get(pk=user.pk)
            if (
                not user.is_staking_opted_in
                or not user.is_active
                or user.is_suspended
                or user.probable_spammer
            ):
                raise StakingYieldPrepaymentError(
                    f"User {user.pk} is not eligible for staking yield"
                )
            if StakingYieldPrepayment.objects.filter(
                user=user, remaining_amount__gt=0
            ).exists():
                raise StakingYieldPrepaymentError(
                    f"User {user.pk} already has a prepayment being drawn down"
                )

            prepayment = StakingYieldPrepayment.objects.create(
                user=user,
                amount=amount,
                remaining_amount=amount,
                created_by=created_by,
                note=note,
            )
            distribution = Distributor(
                create_staking_yield_distribution(amount),
                user,
                prepayment,
                time.time(),
                lock_type=Balance.LockType.FUNDING_CREDIT,
            ).distribute_locked_balance()
            prepayment.distribution = distribution
            prepayment.save(update_fields=["distribution", "updated_date"])

        logger.info(
            "Created staking yield prepayment pk=%d user=%d amount=%s",
            prepayment.pk,
            user.pk,
            amount,
        )
        return prepayment

    @staticmethod
    def remaining_for_user(user) -> Decimal:
        return sum(
            StakingYieldPrepayment.objects.filter(
                user=user, remaining_amount__gt=0
            ).values_list("remaining_amount", flat=True),
            Decimal(0),
        )
