import logging
from decimal import Decimal

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Q, Sum
from django.db.models.functions import Coalesce

from analytics.tasks import track_revenue_event
from purchase.endaoment import EndaomentService
from purchase.models import (
    Balance,
    FundingDistribution,
    FundingPool,
    Fundraise,
    Grant,
    GrantApplication,
    Purchase,
    RscExchangeRate,
    UsdFundraiseContribution,
)
from purchase.related_models.constants import (
    MAXIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_RSC,
    MINIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_RSC,
    MINIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_USD_CENTS,
    USD_FUNDRAISE_FEE_PERCENT,
)
from purchase.related_models.constants.currency import RSC, USD
from purchase.services.fundraise_notification_service import (
    FundraiseNotificationService,
)
from purchase.services.fundraise_service import FundraiseService
from reputation.models import BountyFee, Escrow
from reputation.utils import calculate_bounty_fees, deduct_bounty_fees
from user.models import User

logger = logging.getLogger(__name__)


class FundingPoolService:
    """Service for FundingPool contributions, distributions, and lifecycle helpers."""

    def __init__(
        self,
        fundraise_notification_service: FundraiseNotificationService | None = None,
        endaoment_service: EndaomentService | None = None,
        fundraise_service: FundraiseService | None = None,
    ) -> None:
        """Configure notifications and the Endaoment transfer for pool gifts."""
        self.fundraise_notification_service = (
            fundraise_notification_service or FundraiseNotificationService()
        )
        self.fundraise_service = fundraise_service or FundraiseService(
            endaoment_service=endaoment_service,
            fundraise_notification_service=self.fundraise_notification_service,
        )

    def create_pool_for_grant(self, grant: Grant) -> FundingPool:
        """Create the community contribution pot for a grant (one pool per grant)."""
        pool, _created = FundingPool.objects.get_or_create(
            grant=grant,
            defaults={"created_by": grant.created_by},
        )
        return pool

    def create_contribution(
        self,
        user: User,
        pool: FundingPool,
        amount: Decimal,
        currency: str = RSC,
        use_credits: bool = True,
        origin_fund_id: str | None = None,
    ) -> Purchase | UsdFundraiseContribution:
        """
        Validate and create a contribution to a funding pool.

        RSC: fees and balance debits follow the fundraise pattern; the net
        amount is credited to ``pool.amount_holding``.
        USD: a donor-advised fund gift (``amount`` in whole cents), see
        ``create_daf_contribution``.

        Raises:
            ValueError: If the pool, currency, or amount is invalid.
        """
        if currency == USD and not origin_fund_id:
            raise ValueError("origin_fund_id is required for USD contributions")
        if origin_fund_id and currency != USD:
            raise ValueError("origin_fund_id requires USD amount_currency")

        if not pool.is_valid_for_contribution:
            raise ValueError("Funding pool is not open")

        if currency == USD:
            return self.create_daf_contribution(
                user, pool, amount, origin_fund_id=origin_fund_id
            )

        if currency != RSC:
            raise ValueError("Only RSC and USD contributions are supported")

        try:
            amount = Decimal(amount)
        except Exception as error:
            raise ValueError("Invalid amount") from error

        min_rsc = MINIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_RSC
        max_rsc = MAXIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_RSC
        if amount < min_rsc or amount > max_rsc:
            raise ValueError(f"Invalid amount. Minimum is {min_rsc}")

        return self.create_rsc_contribution(user, pool, amount, use_credits=use_credits)

    def create_rsc_contribution(
        self,
        user: User,
        pool: FundingPool,
        amount: Decimal,
        use_credits: bool = True,
    ) -> Purchase:
        """
        Create an RSC contribution to a funding pool.

        When ``use_credits`` is True, the full ``amount + fee`` must be covered
        by funding credits. Otherwise, promotional RSC is consumed first and
        available RSC covers any remainder.

        Raises:
            ValueError: If amount, fees, pool status, or balance is invalid.
        """
        try:
            amount = Decimal(str(amount))
        except (ArithmeticError, TypeError, ValueError) as error:
            raise ValueError("Invalid amount") from error

        if not amount.is_finite() or amount <= 0:
            raise ValueError("Invalid amount")

        fee, rh_fee, dao_fee, fee_object = calculate_bounty_fees(amount)
        total_cost = amount + fee

        if any(
            not value.is_finite() or value < 0
            for value in (fee, rh_fee, dao_fee, total_cost)
        ):
            raise ValueError("Invalid fee configuration")

        with transaction.atomic():
            pool = (
                FundingPool.objects.select_for_update()
                .select_related("grant")
                .get(id=pool.id)
            )
            if not pool.is_valid_for_contribution:
                raise ValueError("Funding pool is not open")

            user = User.objects.select_for_update().get(id=user.id)

            allocations = FundraiseService._allocate_contribution_spend(
                user, total_cost, use_credits
            )

            purchase = Purchase.objects.create(
                user=user,
                content_type=ContentType.objects.get_for_model(FundingPool),
                object_id=pool.id,
                purchase_method=Purchase.OFF_CHAIN,
                purchase_type=Purchase.FUNDING_POOL_CONTRIBUTION,
                paid_status=Purchase.PAID,
                amount=amount,
                rsc_usd_rate=RscExchangeRate.get_latest(),
            )

            deduct_bounty_fees(user, fee, rh_fee, dao_fee, fee_object)

            remaining_amount = amount

            for alloc in allocations:
                alloc_amount = alloc["amount"]
                amount_used = min(alloc_amount, remaining_amount)
                fee_used = alloc_amount - amount_used

                if amount_used > 0:
                    Balance.objects.create(
                        user=user,
                        content_type=ContentType.objects.get_for_model(Purchase),
                        object_id=purchase.id,
                        amount=f"-{amount_used.to_eng_string()}",
                        is_locked=alloc["is_locked"],
                        lock_type=alloc["lock_type"],
                        purchase=purchase,
                    )

                if fee_used > 0:
                    Balance.objects.create(
                        user=user,
                        content_type=ContentType.objects.get_for_model(BountyFee),
                        object_id=fee_object.id,
                        amount=f"-{fee_used.to_eng_string()}",
                        is_locked=alloc["is_locked"],
                        lock_type=alloc["lock_type"],
                        purchase=purchase,
                    )

                remaining_amount -= amount_used

            track_revenue_event.apply_async(
                (
                    user.id,
                    "FUNDING_POOL_CONTRIBUTION_FEE",
                    rh_fee.to_eng_string(),
                    None,
                    "OFF_CHAIN",
                ),
                priority=1,
            )

            pool.amount_holding += amount
            pool.save(update_fields=["amount_holding", "updated_date"])

            transaction.on_commit(
                lambda: self.fundraise_notification_service.notify_grant_authors(
                    purchase.id
                ),
                robust=True,
            )

        return purchase

    def create_daf_contribution(
        self,
        user: User,
        pool: FundingPool,
        amount_cents,
        origin_fund_id: str,
    ) -> UsdFundraiseContribution:
        """
        Give dollars to a funding pool from the donor's donor-advised fund.

        Endaoment moves ``amount + 9%`` from the donor's fund to the
        ResearchHub Charitable Fund. The gift is recorded as a
        ``UsdFundraiseContribution`` on the pool (a gift row); the dollars
        reach proposals later through ``distribute_daf``.

        Raises:
            ValueError: If the pool does not accept DAF gifts, the amount is
                invalid, or the Endaoment transfer fails.
        """
        if not origin_fund_id:
            raise ValueError("origin_fund_id is required for USD contributions")

        amount_cents = self.fundraise_service.validate_usd_amount_cents(amount_cents)
        fee_cents = (amount_cents * USD_FUNDRAISE_FEE_PERCENT) // 100
        total_amount_cents = amount_cents + fee_cents

        with transaction.atomic():
            pool = (
                FundingPool.objects.select_for_update()
                .select_related("grant")
                .get(id=pool.id)
            )
            if not pool.is_valid_for_contribution:
                raise ValueError("Funding pool is not open")
            if not pool.accepts_daf:
                raise ValueError(
                    "This funding pool does not accept donor-advised fund gifts"
                )

            user = User.objects.select_for_update().get(id=user.id)

            endaoment_transfer_id = self.fundraise_service.submit_daf_transfer(
                user, origin_fund_id, total_amount_cents
            )
            # Money has left the donor's fund; keep a trace even if the write
            # below fails, so staff can match the transfer by hand.
            logger.info(
                "Endaoment transfer %s submitted for funding pool %s "
                "(user=%s, amount_cents=%s, fee_cents=%s)",
                endaoment_transfer_id,
                pool.id,
                user.id,
                amount_cents,
                fee_cents,
            )

            contribution = UsdFundraiseContribution.objects.create(
                user=user,
                funding_pool=pool,
                amount_cents=amount_cents,
                fee_cents=fee_cents,
                status=UsdFundraiseContribution.Status.SUBMITTED,
                origin_fund_id=origin_fund_id,
                destination_org_id="",
                endaoment_transfer_id=endaoment_transfer_id,
            )

            transaction.on_commit(
                lambda: self.fundraise_notification_service.notify_grant_authors_usd(
                    contribution.id
                ),
                robust=True,
            )
            transaction.on_commit(
                lambda: track_revenue_event.apply_async(
                    (
                        user.id,
                        "FUNDING_POOL_DAF_FEE_USD",
                        str(fee_cents / 100.0),
                        None,
                        "USD",
                    ),
                    priority=1,
                ),
                robust=True,
            )

        return contribution

    def _resolve_distribution_target(
        self,
        pool: FundingPool,
        application_id: int,
    ) -> tuple[GrantApplication, Fundraise]:
        """Resolve a grant application and its proposal fundraise for distribution.

        The application must belong to the same grant as ``pool`` and its
        proposal must be an approved (non-removed) preregistration, matching
        ``GrantApplication.with_approved_proposal()``.

        Raises:
            ValueError: If the application or proposal fundraise cannot be used.
        """
        try:
            application = GrantApplication.objects.select_related(
                "preregistration_post",
                "preregistration_post__unified_document",
            ).get(id=application_id)
        except GrantApplication.DoesNotExist as error:
            raise ValueError("Grant application does not exist") from error

        if application.grant_id != pool.grant_id:
            raise ValueError("Application does not belong to this grant")

        if not application.has_approved_proposal():
            raise ValueError("Application proposal is not approved")

        fundraise = (
            Fundraise.objects.filter(
                unified_document_id=application.preregistration_post.unified_document_id,
            )
            .order_by("-created_date")
            .first()
        )
        if fundraise is None:
            raise ValueError("Proposal fundraise does not exist")

        return application, fundraise

    def distribute(
        self,
        pool: FundingPool,
        distributed_by: User,
        amount: Decimal,
        application_id: int,
    ) -> FundingDistribution:
        """
        Move RSC from a funding pool into an OPEN proposal fundraise escrow.

        Creates an audit ``Purchase`` on the proposal fundraise with no user
        Balance debit and no second bounty fee (fees were taken on contribute).

        Raises:
            ValueError: If amount, pool, application, or fundraise is invalid.
        """
        try:
            amount = Decimal(str(amount))
        except (ArithmeticError, TypeError, ValueError) as error:
            raise ValueError("Invalid amount") from error

        if not amount.is_finite() or amount <= 0:
            raise ValueError("Invalid amount")

        application, fundraise = self._resolve_distribution_target(pool, application_id)

        with transaction.atomic():
            fundraise = Fundraise.objects.select_for_update().get(id=fundraise.id)
            if fundraise.status != Fundraise.OPEN:
                raise ValueError("Fundraise is not open")
            if fundraise.is_expired():
                raise ValueError("Fundraise is expired")
            if not fundraise.escrow_id:
                raise ValueError("Fundraise escrow is not set")

            pool = FundingPool.objects.select_for_update().get(id=pool.id)
            if not pool.is_valid_for_distribution:
                raise ValueError("Funding pool is not open")

            if amount > pool.amount_holding:
                raise ValueError("Insufficient pool balance")

            escrow = Escrow.objects.select_for_update().get(id=fundraise.escrow_id)

            pool.amount_holding -= amount
            pool.amount_distributed += amount
            pool.save(
                update_fields=[
                    "amount_holding",
                    "amount_distributed",
                    "updated_date",
                ]
            )

            # Audit row only — no Balance debit;
            purchase = Purchase.objects.create(
                user=distributed_by,
                content_type=ContentType.objects.get_for_model(Fundraise),
                object_id=fundraise.id,
                purchase_method=Purchase.OFF_CHAIN,
                purchase_type=Purchase.FUNDRAISE_CONTRIBUTION,
                paid_status=Purchase.PAID,
                amount=amount,
                rsc_usd_rate=RscExchangeRate.get_latest(),
            )

            escrow.amount_holding += amount
            escrow.save(update_fields=["amount_holding", "updated_date"])

            distribution = FundingDistribution.objects.create(
                pool=pool,
                distributed_by=distributed_by,
                amount=amount,
                application=application,
                target_fundraise=fundraise,
                fundraise_purchase=purchase,
                status=FundingDistribution.APPLIED,
            )

            transaction.on_commit(
                lambda: self.fundraise_notification_service.notify_contribution_authors(
                    purchase.id, RSC
                ),
                robust=True,
            )

        return distribution

    def distribute_daf(
        self,
        pool: FundingPool,
        distributed_by: User,
        amount_cents: int,
        application_id: int,
    ) -> list[UsdFundraiseContribution]:
        """
        Allocate donor-advised fund dollars from a pool to a nonprofit proposal.

        No money moves: each pool gift used (oldest first) gets an allocation
        row on the proposal fundraise, credited to the gift's donor. Staff pay
        the proposal's nonprofit from the ResearchHub Charitable Fund at
        completion, as for direct DAF gifts. If the proposal closes, the
        allocation rows are refunded and the dollars return to the pool.

        Raises:
            ValueError: If the amount, pool, application, proposal, or DAF
                balance is invalid.
        """
        try:
            amount_cents = int(amount_cents)
        except TypeError, ValueError:
            raise ValueError("Invalid amount") from None
        if amount_cents < MINIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_USD_CENTS:
            raise ValueError("Invalid amount. Minimum is $1.00")

        application, fundraise = self._resolve_distribution_target(pool, application_id)

        nonprofit_org = fundraise.get_nonprofit_org()
        destination_org_id = nonprofit_org.endaoment_org_id if nonprofit_org else None
        if not destination_org_id:
            raise ValueError("Proposal is not linked to a nonprofit")

        with transaction.atomic():
            fundraise = Fundraise.objects.select_for_update().get(id=fundraise.id)
            if fundraise.status != Fundraise.OPEN:
                raise ValueError("Fundraise is not open")
            if fundraise.is_expired():
                raise ValueError("Fundraise is expired")

            pool = FundingPool.objects.select_for_update().get(id=pool.id)
            if not pool.is_valid_for_distribution:
                raise ValueError("Funding pool is not open")

            if amount_cents > pool.daf_holding_cents():
                raise ValueError("Insufficient donor-advised fund balance")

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

            allocations = []
            remaining_cents = amount_cents
            for gift in gifts:
                if remaining_cents <= 0:
                    break
                available_cents = gift.amount_cents - gift.allocated_cents
                if available_cents <= 0:
                    continue
                part_cents = min(available_cents, remaining_cents)
                allocations.append(
                    UsdFundraiseContribution.objects.create(
                        user=gift.user,
                        fundraise=fundraise,
                        amount_cents=part_cents,
                        fee_cents=0,
                        status=UsdFundraiseContribution.Status.SUBMITTED,
                        origin_fund_id=gift.origin_fund_id,
                        destination_org_id=destination_org_id,
                        endaoment_transfer_id=gift.endaoment_transfer_id,
                        source_contribution=gift,
                        distributed_by=distributed_by,
                    )
                )
                remaining_cents -= part_cents

            if remaining_cents > 0:
                # Holding said there was enough; the gifts disagree.
                logger.error(
                    "DAF allocation for pool %s short by %s cents",
                    pool.id,
                    remaining_cents,
                )
                raise ValueError("Insufficient donor-advised fund balance")

            logger.info(
                "Allocated %s DAF cents from pool %s to fundraise %s "
                "(application=%s, by user %s, rows=%s)",
                amount_cents,
                pool.id,
                fundraise.id,
                application.id,
                distributed_by.id,
                [allocation.id for allocation in allocations],
            )

            allocation_ids = [allocation.id for allocation in allocations]
            transaction.on_commit(
                lambda: self.fundraise_notification_service.notify_daf_allocation(
                    allocation_ids
                ),
                robust=True,
            )

        return allocations
