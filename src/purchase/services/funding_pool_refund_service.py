import logging
import time
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Q, Sum
from django.db.models.functions import Coalesce

from purchase.models import (
    Balance,
    FundingPool,
    Grant,
    Purchase,
    UsdFundraiseContribution,
)
from purchase.services.fundraise_service import FundraiseService
from reputation.distributions import create_bounty_refund_distribution
from reputation.distributor import Distributor
from reputation.models import BountyFee
from user.models import User

logger = logging.getLogger(__name__)

# Balance amounts carry 10 decimal places; refunds round down to it so the
# refunded total never exceeds what the pool holds.
RSC_QUANTUM = Decimal("0.0000000001")

REFUNDABLE_GRANT_STATUSES = (Grant.CLOSED, Grant.COMPLETED)

DAF_REFUND_CSV_HEADERS = [
    "funding_pool_id",
    "grant_id",
    "contribution_id",
    "contributor_name",
    "contributor_email",
    "amount_usd",
    "fee_usd",
    "refunded_usd",
    "refunded_fee_usd",
    "origin_fund_id",
    "endaoment_transfer_id",
    "contribution_date",
    "status",
]


@dataclass
class RscRefundLine:
    """One debit of a pool gift and the part of it to give back."""

    user: User
    debit: Balance
    amount: Decimal
    is_fee: bool


@dataclass
class DafRefundLine:
    """One DAF pool gift and its unallocated cents to give back."""

    contribution: UsdFundraiseContribution
    cents: int


@dataclass
class PoolRefundPlan:
    rsc_lines: list[RscRefundLine] = field(default_factory=list)
    daf_lines: list[DafRefundLine] = field(default_factory=list)

    @property
    def rsc_amount(self) -> Decimal:
        return sum((line.amount for line in self.rsc_lines if not line.is_fee), 0)

    @property
    def rsc_fee(self) -> Decimal:
        return sum((line.amount for line in self.rsc_lines if line.is_fee), 0)

    @property
    def daf_cents(self) -> int:
        return sum(line.cents for line in self.daf_lines)

    @property
    def is_empty(self) -> bool:
        return not self.rsc_lines and not self.daf_lines


class FundingPoolRefundService:
    """
    Return a funding pool's unallocated money to the people who gave it.

    RSC: the pool is one shared balance, so what is left is split by share.
    Every gift (and its fee) gets back the same fraction:
    ``amount_holding / sum of all RSC gifts``. Each debit is refunded with the
    lock type it was paid with, so funding credits come back as credits.

    DAF: dollars are allocated gift by gift, so each gift's unallocated cents
    are known. They are recorded as refunded; staff return them through
    Endaoment, as for closed fundraises.

    Running the refund again later only returns money that came back to the
    pool since (a funded proposal that closed).
    """

    def __init__(self, fundraise_service: FundraiseService | None = None) -> None:
        self.fundraise_service = fundraise_service or FundraiseService()

    def build_plan(self, pool: FundingPool) -> PoolRefundPlan:
        """Work out who gets what, from the pool's own records only."""
        if pool.amount_matched > 0:
            # What is left can't be told apart from the match, which is not theirs.
            raise ValueError("A pool that got match money can't be refunded")
        return PoolRefundPlan(
            rsc_lines=self._rsc_lines(pool),
            daf_lines=self._daf_lines(pool),
        )

    def preview(self, pool: FundingPool) -> dict:
        """Per-contributor totals for the moderator confirmation screen."""
        pool = FundingPool.objects.get(id=pool.id)
        plan = self.build_plan(pool)

        contributors: dict[int, dict] = {}

        def entry(user: User) -> dict:
            if user.id not in contributors:
                contributors[user.id] = {
                    "user_id": user.id,
                    "first_name": user.first_name,
                    "last_name": user.last_name,
                    "rsc_amount": Decimal(0),
                    "rsc_fee": Decimal(0),
                    "daf_cents": 0,
                }
            return contributors[user.id]

        for line in plan.rsc_lines:
            key = "rsc_fee" if line.is_fee else "rsc_amount"
            entry(line.user)[key] += line.amount
        for line in plan.daf_lines:
            entry(line.contribution.user)["daf_cents"] += line.cents

        return {
            "funding_pool_id": pool.id,
            "rsc_amount": plan.rsc_amount,
            "rsc_fee": plan.rsc_fee,
            "daf_cents": plan.daf_cents,
            "contributors": list(contributors.values()),
        }

    def refund(self, pool: FundingPool, refunded_by: User) -> PoolRefundPlan:
        """
        Close the pool and refund its unallocated money to contributors.

        The RFP must be closed (or completed) first; an expired RFP whose
        status is still open does not count. Runs in one transaction with the pool
        row locked, and the plan is built after the lock, so two requests at
        once cannot refund the same money twice.

        Raises:
            ValueError: If the RFP is still open or there is nothing to refund.
            RuntimeError: If a balance credit fails (nothing is saved).
        """
        purchase_ct = ContentType.objects.get_for_model(Purchase)
        bounty_fee_ct = ContentType.objects.get_for_model(BountyFee)

        with transaction.atomic():
            pool = (
                FundingPool.objects.select_for_update()
                .select_related("grant")
                .get(id=pool.id)
            )
            # A deadline passing does not close an RFP: its pool can still be
            # allocated. Only a closed (or completed) RFP can be refunded.
            if pool.grant.status not in REFUNDABLE_GRANT_STATUSES:
                raise ValueError("Close the RFP before refunding its funding pool")

            plan = self.build_plan(pool)
            if plan.is_empty:
                raise ValueError("Funding pool has nothing to refund")

            for line in plan.rsc_lines:
                if line.is_fee and line.debit.content_type_id == bounty_fee_ct.id:
                    ok = self.fundraise_service._refund_fee(
                        line.user, line.debit, line.amount
                    )
                elif not line.is_fee and line.debit.content_type_id == purchase_ct.id:
                    ok = self._credit_contributor(pool, line)
                else:
                    ok = False
                if not ok:
                    raise RuntimeError(
                        f"Failed to refund balance row {line.debit.id} "
                        f"of funding pool {pool.id}"
                    )

            rsc_amount = plan.rsc_amount
            if rsc_amount > pool.amount_holding:
                raise RuntimeError(
                    f"Refund of {rsc_amount} exceeds funding pool {pool.id} "
                    f"holding {pool.amount_holding}"
                )
            pool.amount_holding -= rsc_amount
            pool.amount_refunded += rsc_amount
            pool.status = FundingPool.CLOSED
            pool.save(
                update_fields=[
                    "amount_holding",
                    "amount_refunded",
                    "status",
                    "updated_date",
                ]
            )

            for line in plan.daf_lines:
                gift = line.contribution
                gift.refunded_cents += line.cents
                update_fields = ["refunded_cents", "updated_date"]
                if gift.refunded_cents >= gift.amount_cents:
                    gift.is_refunded = True
                    gift.status = UsdFundraiseContribution.Status.CANCELLED
                    update_fields += ["is_refunded", "status"]
                gift.save(update_fields=update_fields)

            logger.info(
                "Funding pool %s refunded by user %s: %s RSC, %s RSC fee, "
                "%s DAF cents, %s RSC rows, %s DAF gifts",
                pool.id,
                refunded_by.id,
                rsc_amount,
                plan.rsc_fee,
                plan.daf_cents,
                len(plan.rsc_lines),
                len(plan.daf_lines),
            )

        return plan

    def export_daf_refunds(self, pool: FundingPool) -> list[list]:
        """Rows (see ``DAF_REFUND_CSV_HEADERS``) of the pool's refunded DAF
        gifts, for staff to return through Endaoment."""
        gifts = (
            pool.daf_contributions.filter(refunded_cents__gt=0)
            .select_related("user")
            .order_by("created_date", "id")
        )
        rows = []
        for gift in gifts:
            refunded_fee_cents = (
                gift.fee_cents * gift.refunded_cents // gift.amount_cents
                if gift.amount_cents
                else 0
            )
            rows.append(
                [
                    pool.id,
                    pool.grant_id,
                    gift.id,
                    f"{gift.user.first_name} {gift.user.last_name}".strip(),
                    gift.user.email,
                    f"{gift.amount_cents / 100:.2f}",
                    f"{gift.fee_cents / 100:.2f}",
                    f"{gift.refunded_cents / 100:.2f}",
                    f"{refunded_fee_cents / 100:.2f}",
                    gift.origin_fund_id,
                    gift.endaoment_transfer_id or "",
                    gift.created_date.strftime("%Y-%m-%d %H:%M:%S"),
                    gift.status,
                ]
            )
        return rows

    def _rsc_lines(self, pool: FundingPool) -> list[RscRefundLine]:
        holding = Decimal(pool.amount_holding)
        if holding <= 0:
            return []

        gifts = list(
            Purchase.objects.filter(
                content_type=ContentType.objects.get_for_model(FundingPool),
                object_id=pool.id,
                purchase_type=Purchase.FUNDING_POOL_CONTRIBUTION,
                paid_status=Purchase.PAID,
            )
            .select_related("user")
            .order_by("id")
        )
        total = sum((Decimal(gift.amount) for gift in gifts), Decimal(0))
        if total <= 0:
            raise ValueError("Funding pool has no RSC contributions to refund")
        if holding > total:
            # More money in the pool than was ever given: the records are off.
            raise ValueError("Funding pool holding exceeds its contributions")

        ratio = holding / total
        purchase_ct = ContentType.objects.get_for_model(Purchase)
        bounty_fee_ct = ContentType.objects.get_for_model(BountyFee)

        lines = []
        for gift in gifts:
            for debit in Balance.objects.filter(purchase=gift).order_by("id"):
                debit_amount = Decimal(debit.amount)
                if not debit_amount.is_finite() or debit_amount > 0:
                    raise ValueError(
                        f"Unexpected balance row {debit.id} on pool gift {gift.id}"
                    )
                if debit.content_type_id not in (purchase_ct.id, bounty_fee_ct.id):
                    raise ValueError(
                        f"Unexpected balance row {debit.id} on pool gift {gift.id}"
                    )
                part = (-debit_amount * ratio).quantize(RSC_QUANTUM, ROUND_DOWN)
                if part > 0:
                    lines.append(
                        RscRefundLine(
                            user=gift.user,
                            debit=debit,
                            amount=part,
                            is_fee=debit.content_type_id == bounty_fee_ct.id,
                        )
                    )
        return lines

    def _daf_lines(self, pool: FundingPool) -> list[DafRefundLine]:
        gifts = (
            pool.daf_contributions.not_refunded()
            .select_related("user")
            .annotate(
                allocated_cents=Coalesce(
                    Sum(
                        "allocations__amount_cents",
                        filter=Q(allocations__is_refunded=False),
                    ),
                    0,
                )
            )
            .order_by("created_date", "id")
        )
        lines = []
        for gift in gifts:
            cents = gift.amount_cents - gift.refunded_cents - gift.allocated_cents
            if cents > 0:
                lines.append(DafRefundLine(contribution=gift, cents=cents))
        return lines

    def _credit_contributor(self, pool: FundingPool, line: RscRefundLine) -> bool:
        """Credit the contributor with the lock type the gift was paid with."""
        distributor = Distributor(
            create_bounty_refund_distribution(line.amount),
            line.user,
            pool,
            time.time(),
            giver=line.user,
            is_locked=line.debit.is_locked,
            lock_type=line.debit.lock_type,
        )
        record = distributor.distribute()
        return record.distributed_status != "FAILED"
