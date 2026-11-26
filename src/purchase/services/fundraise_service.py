import logging
import time
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from analytics.tasks import track_revenue_event
from purchase.endaoment import EndaomentService
from purchase.models import (
    Balance,
    EndaomentAccount,
    FundingDistribution,
    FundingPool,
    Fundraise,
    Grant,
    Purchase,
    RscExchangeRate,
    UsdFundraiseContribution,
)
from purchase.related_models.constants import (
    MAXIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_RSC,
    MAXIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_USD_CENTS,
    MINIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_RSC,
    MINIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_USD_CENTS,
    USD_FUNDRAISE_FEE_PERCENT,
)
from purchase.related_models.constants.currency import RSC, USD
from purchase.serializers.fundraise_create_serializer import FundraiseCreateSerializer
from purchase.services.fundraise_notification_service import (
    FundraiseNotificationService,
)
from referral.services.referral_bonus_service import ReferralBonusService
from reputation.distributions import create_bounty_refund_distribution
from reputation.distributor import Distributor
from reputation.models import BountyFee, Escrow
from reputation.utils import calculate_bounty_fees, deduct_bounty_fees
from researchhub_document.related_models.researchhub_post_model import ResearchhubPost
from researchhub_document.related_models.researchhub_unified_document_model import (
    ResearchhubUnifiedDocument,
)
from user.models import User

USD_CONTRIBUTION_CSV_HEADERS = [
    "fundraise_id",
    "fundraise_status",
    "fundraise_goal_amount_usd",
    "document_title",
    "nonprofit_name",
    "contribution_id",
    "contributor_name",
    "contributor_email",
    "amount_usd",
    "fee_usd",
    "net_amount_usd",
    "origin_fund_id",
    "destination_org_id",
    "endaoment_transfer_id",
    "contribution_date",
    "status",
    "is_refunded",
    "source_contribution_id",
    "rfp_title",
]

logger = logging.getLogger(__name__)

AWARD_PROPOSAL_CONTRIBUTION_DENIED = (
    "Only the grant creator can contribute to an award proposal"
)


class FundraiseService:
    """Service for managing fundraise-related operations."""

    def __init__(
        self,
        referral_bonus_service: ReferralBonusService | None = None,
        endaoment_service: EndaomentService | None = None,
        fundraise_notification_service: FundraiseNotificationService | None = None,
    ) -> None:
        """Configure referral, transfer, and contribution notification services."""
        self.referral_bonus_service = referral_bonus_service or ReferralBonusService()
        self.endaoment_service = endaoment_service or EndaomentService()
        self.fundraise_notification_service = (
            fundraise_notification_service or FundraiseNotificationService()
        )

    def validate_fundraise_for_contribution(
        self, fundraise: Fundraise, user: User, check_self_contribution: bool = True
    ) -> tuple[bool, str | None]:
        """
        Validates that a fundraise is valid for contributions.

        Args:
            fundraise: The fundraise to validate
            user: The user attempting to contribute
            check_self_contribution: Whether to check if user is contributing to
                own fundraise

        Returns:
            Tuple of (is_valid, error_message). If valid, error_message is None.

        Award proposals accept a payment only from the grant creator. That
        check runs even when ``check_self_contribution`` is False.
        """
        error = self._contribution_block_reason(fundraise)
        if error:
            return False, error

        award_error = self.award_proposal_contribution_error(fundraise, user)
        if award_error:
            return False, award_error

        if check_self_contribution and fundraise.created_by.id == user.id:
            nonprofit_org = fundraise.get_nonprofit_org()
            if not nonprofit_org:
                return False, "Cannot contribute to your own fundraise"

        return True, None

    @staticmethod
    def award_proposal_contribution_error(
        fundraise: Fundraise, user: User | None
    ) -> str | None:
        """Return an error when ``user`` cannot pay an award proposal."""
        creator_ids = set(
            Grant.objects.filter(
                funding_mechanism=Grant.AWARD,
                applications__preregistration_post__unified_document_id=(
                    fundraise.unified_document_id
                ),
            ).values_list("created_by_id", flat=True)
        )
        if not creator_ids:
            return None
        if user is not None and getattr(user, "id", None) in creator_ids:
            return None
        return AWARD_PROPOSAL_CONTRIBUTION_DENIED

    def create_contribution(
        self,
        user: User,
        fundraise: Fundraise,
        amount: Decimal,
        currency: str = RSC,
        check_self_contribution: bool = True,
        origin_fund_id: str | None = None,
        use_credits: bool = True,
    ) -> tuple[Purchase | None, str | None]:
        """
        Validates and creates a contribution to a fundraise.
        Handles both RSC and USD contributions with limit validation.

        Args:
            user: The user making the contribution
            fundraise: The fundraise to contribute to
            amount: The contribution amount (RSC as Decimal, USD in cents as int)
            currency: The currency type (RSC or USD)
            check_self_contribution: Whether to check if user is contributing to own
                fundraise. Award proposals still reject everyone except the grant
                creator when this is False.
            origin_fund_id: The Endaoment fund (DAF) ID of the doner for USD grants
            use_credits: For RSC contributions, which balance pool pays for
                ``amount + fee``. When True, pay entirely from funding credits.
                When False, spend promotional RSC first and available RSC
                second. Ignored for USD contributions.

        Returns:
            Tuple of (contribution, error_message). If successful, error_message
                is None.
            If failed, contribution is None and error_message contains the reason.
        """
        # Validate fundraise
        is_valid, error = self.validate_fundraise_for_contribution(
            fundraise, user, check_self_contribution
        )
        if not is_valid:
            return None, error

        if currency == USD:
            # USD contributions use cents
            try:
                amount_cents = self.validate_usd_amount_cents(amount)
            except ValueError as error:
                return None, str(error)

            return self.create_usd_contribution(
                user=user,
                fundraise=fundraise,
                amount_cents=amount_cents,
                origin_fund_id=origin_fund_id,
            )

        else:
            # RSC contributions
            try:
                amount = Decimal(amount)
            except Exception:
                return None, "Invalid amount"

            min_rsc = MINIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_RSC
            max_rsc = MAXIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_RSC
            if amount < min_rsc or amount > max_rsc:
                return None, f"Invalid amount. Minimum is {min_rsc}"

            return self.create_rsc_contribution(
                user, fundraise, amount, use_credits=use_credits
            )

    def ensure_award_fundraise(
        self,
        grant: Grant,
        post: ResearchhubPost,
        *,
        goal_currency: str = USD,
        end_date: datetime | None = None,
    ) -> Fundraise | None:
        """Open a goal-0 fundraise when an existing proposal joins an award grant."""
        if grant.funding_mechanism != Grant.AWARD:
            return None

        fundraises = Fundraise.objects.filter(
            unified_document_id=post.unified_document_id
        )
        existing = (
            fundraises.filter(status=Fundraise.OPEN)
            .select_related("escrow")
            .order_by("-created_date")
            .first()
        )
        if existing is None:
            if fundraises.exists():
                return fundraises.order_by("-created_date").first()
        else:
            if existing.has_received_funding() or existing.is_expired():
                return existing
            if existing.goal_amount != 0:
                existing.goal_amount = Decimal(0)
                existing.save(update_fields=["goal_amount", "updated_date"])
            return existing

        fundraise_data = {
            "goal_amount": Decimal(0),
            "goal_currency": goal_currency,
            "unified_document_id": post.unified_document_id,
            "recipient_user_id": post.created_by_id,
        }
        if end_date is not None:
            fundraise_data["end_date"] = end_date

        serializer = FundraiseCreateSerializer(
            data=fundraise_data,
            context={"allow_zero_goal": True},
        )
        serializer.is_valid(raise_exception=True)
        return self.create_fundraise_with_escrow(
            user=post.created_by,
            unified_document=post.unified_document,
            goal_amount=serializer.validated_data["goal_amount"],
            goal_currency=serializer.validated_data["goal_currency"],
            end_date=serializer.validated_data.get("end_date"),
        )

    def create_fundraise_with_escrow(
        self,
        user: User,
        unified_document: ResearchhubUnifiedDocument,
        goal_amount: Decimal,
        goal_currency: str = USD,
        status: str = Fundraise.OPEN,
        end_date=None,
    ) -> Fundraise:
        """
        Creates a fundraise with its associated escrow.
        All input validation is handled by FundraiseCreateSerializer.
        """
        create_kwargs = {
            "created_by": user,
            "unified_document": unified_document,
            "goal_amount": goal_amount,
            "goal_currency": goal_currency,
            "status": status,
        }
        if end_date is not None:
            create_kwargs["end_date"] = end_date
        fundraise = Fundraise.objects.create(**create_kwargs)

        escrow = Escrow.objects.create(
            created_by=user,
            hold_type=Escrow.FUNDRAISE,
            content_type=ContentType.objects.get_for_model(Fundraise),
            object_id=fundraise.id,
        )
        fundraise.escrow = escrow
        fundraise.save()

        return fundraise

    def validate_goal_amount(
        self, fundraise, goal_amount, goal_currency=USD
    ) -> Decimal:
        """Reject a goal change that the update would not apply."""
        try:
            goal_amount = Decimal(goal_amount)
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValidationError("Invalid goal_amount") from exc

        if not goal_amount.is_finite():
            raise ValidationError("Invalid goal_amount")

        if goal_amount <= 0:
            raise ValidationError("goal_amount must be greater than 0")

        try:
            Fundraise._meta.get_field("goal_amount").run_validators(goal_amount)
        except DjangoValidationError as exc:
            raise ValidationError("goal_amount is out of range") from exc

        if goal_currency != USD:
            raise ValidationError("goal_currency must be USD")

        if fundraise.status != Fundraise.OPEN:
            raise ValidationError("Only OPEN fundraises can update their goal")

        return goal_amount

    def update_goal_amount(
        self,
        fundraise: Fundraise,
        goal_amount: Decimal,
        goal_currency: str = USD,
    ) -> Fundraise:
        """Update an OPEN fundraise goal."""
        goal_amount = self.validate_goal_amount(fundraise, goal_amount, goal_currency)

        with transaction.atomic():
            locked = Fundraise.objects.select_for_update().get(pk=fundraise.pk)
            if locked.status != Fundraise.OPEN:
                raise ValidationError("Only OPEN fundraises can update their goal")

            locked.goal_amount = goal_amount
            locked.goal_currency = goal_currency
            locked.save(update_fields=["goal_amount", "goal_currency", "updated_date"])
            return locked

    def create_rsc_contribution(
        self,
        user: User,
        fundraise: Fundraise,
        amount: Decimal,
        use_credits: bool = True,
    ) -> tuple[Purchase | None, str | None]:
        """
        Creates an RSC contribution to a fundraise.

        When ``use_credits`` is True, the full ``amount + fee`` must be covered
        by funding credits. Otherwise, promotional RSC is consumed first and
        available RSC covers any remainder.

        Args:
            user: The user making the contribution
            fundraise: The fundraise to contribute to
            amount: The contribution amount in RSC
            use_credits: When True, pay entirely from funding credits. When
                False, pay from promotional RSC and then available RSC.

        Returns:
            Tuple of (purchase, error_message). If successful, error_message is None.
            If failed, purchase is None and error_message contains the reason.
        """
        try:
            amount = Decimal(str(amount))
        except ArithmeticError, TypeError, ValueError:
            return None, "Invalid amount"

        if not amount.is_finite() or amount <= 0:
            return None, "Invalid amount"

        # Calculate fees
        fee, rh_fee, dao_fee, fee_object = calculate_bounty_fees(amount)
        total_cost = amount + fee

        if any(
            not value.is_finite() or value < 0
            for value in (fee, rh_fee, dao_fee, total_cost)
        ):
            return None, "Invalid fee configuration"

        with transaction.atomic():
            # Serialize contributions with close/complete/reopen so a stale
            # OPEN fundraise cannot accept a debit after its escrow is settled.
            fundraise = Fundraise.objects.select_for_update().get(id=fundraise.id)
            error = self._contribution_block_reason(fundraise)
            if error:
                return None, error
            if not fundraise.escrow_id:
                return None, "Fundraise escrow is not set"

            user = User.objects.select_for_update().get(id=user.id)
            escrow = Escrow.objects.select_for_update().get(id=fundraise.escrow_id)

            try:
                allocations = self._allocate_contribution_spend(
                    user, total_cost, use_credits
                )
            except ValueError as error:
                return None, str(error)

            # Create purchase object
            purchase = Purchase.objects.create(
                user=user,
                content_type=ContentType.objects.get_for_model(Fundraise),
                object_id=fundraise.id,
                purchase_method=Purchase.OFF_CHAIN,
                purchase_type=Purchase.FUNDRAISE_CONTRIBUTION,
                paid_status=Purchase.PAID,
                amount=amount,
                rsc_usd_rate=RscExchangeRate.get_latest(),
            )

            # Deduct fees
            deduct_bounty_fees(user, fee, rh_fee, dao_fee, fee_object)

            # Create balance debit records, splitting each allocation across
            # the contribution amount and fee.
            remaining_amount = amount

            for alloc in allocations:
                alloc_amount = alloc["amount"]

                # Apply as much of this allocation to the contribution first,
                # then the remainder to fees.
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

            # Track in Amplitude
            rh_fee_str = rh_fee.to_eng_string()
            track_revenue_event.apply_async(
                (
                    user.id,
                    "FUNDRAISE_CONTRIBUTION_FEE",
                    rh_fee_str,
                    None,
                    "OFF_CHAIN",
                ),
                priority=1,
            )

            # Update escrow object
            escrow.amount_holding += amount
            escrow.save(update_fields=["amount_holding", "updated_date"])

            transaction.on_commit(
                lambda: self.fundraise_notification_service.notify_contribution_authors(
                    purchase.id, RSC
                ),
                robust=True,
            )

        return purchase, None

    @staticmethod
    def _allocate_contribution_spend(
        user: User, total_cost: Decimal, use_credits: bool
    ) -> list[dict]:
        """Allocate the fee-inclusive cost from the selected balance sources."""
        try:
            balances_by_type = user.get_locked_balance_by_lock_type()
        except ValueError as error:
            logger.exception("Invalid locked balance state for user %s", user.id)
            raise ValueError("Invalid locked balance state") from error

        if use_credits:
            funding_credits = balances_by_type.get(
                Balance.LockType.FUNDING_CREDIT, Decimal(0)
            )
            if funding_credits < total_cost:
                raise ValueError("Insufficient funding credit balance")

            allocations = [
                {
                    "amount": total_cost,
                    "is_locked": True,
                    "lock_type": Balance.LockType.FUNDING_CREDIT,
                }
            ]
        else:
            available = max(user.get_available_balance(), Decimal(0))
            promotional = balances_by_type.get(Balance.LockType.PROMOTIONAL, Decimal(0))
            if available + promotional < total_cost:
                raise ValueError("Insufficient balance")

            allocations = []
            promotional_spend = min(promotional, total_cost)
            if promotional_spend > 0:
                allocations.append(
                    {
                        "amount": promotional_spend,
                        "is_locked": True,
                        "lock_type": Balance.LockType.PROMOTIONAL,
                    }
                )

            available_spend = total_cost - promotional_spend
            if available_spend > 0:
                allocations.append(
                    {
                        "amount": available_spend,
                        "is_locked": False,
                        "lock_type": None,
                    }
                )

        if not FundraiseService._valid_allocations(allocations, total_cost):
            logger.error(
                "Invalid contribution allocation for user %s: allocations=%s, "
                "total_cost=%s",
                user.id,
                allocations,
                total_cost,
            )
            raise ValueError("Invalid balance state")

        return allocations

    @staticmethod
    def _valid_allocations(allocations: list[dict], total_cost: Decimal) -> bool:
        """Return whether allocations are typed and cover the debit exactly."""
        allocated_total = Decimal(0)

        for allocation in allocations:
            try:
                allocated_amount = Decimal(str(allocation["amount"]))
            except ArithmeticError, KeyError, TypeError, ValueError:
                return False

            is_locked = allocation.get("is_locked")
            lock_type = allocation.get("lock_type")
            valid_lock_state = (is_locked is False and lock_type is None) or (
                is_locked is True and lock_type in Balance.LockType.values
            )
            if not allocated_amount.is_finite() or allocated_amount <= 0:
                return False
            if not valid_lock_state:
                return False

            allocated_total += allocated_amount

        return allocated_total == total_cost

    def create_usd_contribution(
        self,
        user: User,
        fundraise: Fundraise,
        amount_cents: int,
        origin_fund_id: str | None = None,
    ) -> tuple[UsdFundraiseContribution | None, str | None]:
        """
        Creates a USD contribution to a fundraise.

        The Endaoment transfer runs outside any DB transaction, so a rollback
        cannot discard the record of money that has already moved. The fundraise
        is then locked and re-checked; a transfer that raced a close is recorded
        as refunded so it shows up for the manual Endaoment refund.

        Args:
            user: The user making the contribution
            fundraise: The fundraise to contribute to
            amount_cents: The contribution amount in cents
            origin_fund_id: The Endaoment fund (DAF) ID for the grant transfer.

        Returns:
            Tuple of (contribution, error_message). If successful, error_message
                is None.
            If failed, contribution is None and error_message contains the reason.
        """
        # Calculate 9% fee
        fee_cents = (amount_cents * USD_FUNDRAISE_FEE_PERCENT) // 100
        total_amount_cents = amount_cents + fee_cents
        origin_fund_id = origin_fund_id or None

        if not origin_fund_id:
            return None, "origin_fund_id is required for USD contributions"

        # Store intended nonprofit org ID for later manual transfer/refund.
        nonprofit_org = fundraise.get_nonprofit_org()
        destination_org_id = nonprofit_org.endaoment_org_id if nonprofit_org else None
        if not destination_org_id:
            return None, "Fundraise nonprofit org is not set"

        # Fail fast on a fundraise closed since the caller loaded it, before any
        # money moves. Re-checked under the row lock below.
        error = self._contribution_block_reason(Fundraise.objects.get(id=fundraise.id))
        if error:
            return None, error

        try:
            endaoment_transfer_id = self.submit_daf_transfer(
                user, origin_fund_id, total_amount_cents
            )
        except ValueError as error:
            return None, str(error)

        try:
            contribution, error = self._record_usd_contribution(
                user=user,
                fundraise=fundraise,
                amount_cents=amount_cents,
                fee_cents=fee_cents,
                origin_fund_id=origin_fund_id,
                destination_org_id=destination_org_id,
                endaoment_transfer_id=endaoment_transfer_id,
            )
        except Exception:
            logger.exception(
                "Endaoment transfer %s for fundraise %s succeeded but the "
                "contribution was not recorded",
                endaoment_transfer_id,
                fundraise.id,
            )
            raise

        return contribution, error

    @staticmethod
    def _contribution_block_reason(fundraise: Fundraise) -> str | None:
        """Return why the fundraise cannot take a contribution, if anything."""
        if fundraise.status != Fundraise.OPEN:
            return "Fundraise is not open"
        if fundraise.is_expired():
            return "Fundraise is expired"
        return None

    def _record_usd_contribution(
        self,
        user: User,
        fundraise: Fundraise,
        amount_cents: int,
        fee_cents: int,
        origin_fund_id: str,
        destination_org_id: str,
        endaoment_transfer_id: str | None,
    ) -> tuple[UsdFundraiseContribution | None, str | None]:
        """Record a completed Endaoment transfer against the locked fundraise."""
        with transaction.atomic():
            # Serialize with close/complete/reopen so a closing fundraise cannot
            # gain a contribution that its refund pass has already missed.
            fundraise = Fundraise.objects.select_for_update().get(id=fundraise.id)
            user = User.objects.select_for_update().get(id=user.id)

            contribution = UsdFundraiseContribution.objects.create(
                user=user,
                fundraise=fundraise,
                amount_cents=amount_cents,
                fee_cents=fee_cents,
                status=UsdFundraiseContribution.Status.SUBMITTED,
                origin_fund_id=origin_fund_id,
                destination_org_id=destination_org_id,
                endaoment_transfer_id=endaoment_transfer_id,
            )

            error = self._contribution_block_reason(fundraise)
            if error:
                # The money already moved; keep the record so it is refunded.
                logger.error(
                    "Endaoment transfer %s landed on fundraise %s after it "
                    "stopped accepting contributions (%s); marked refunded",
                    endaoment_transfer_id,
                    fundraise.id,
                    error,
                )
                contribution.mark_refunded()
                return None, error

            # Track in Amplitude
            fee_dollars = fee_cents / 100.0
            track_revenue_event.apply_async(
                (
                    user.id,
                    "FUNDRAISE_CONTRIBUTION_FEE_USD",
                    str(fee_dollars),
                    None,
                    "USD",
                ),
                priority=1,
            )

            transaction.on_commit(
                lambda: self.fundraise_notification_service.notify_contribution_authors(
                    contribution.id, USD
                ),
                robust=True,
            )

        return contribution, None

    @staticmethod
    def validate_usd_amount_cents(amount) -> int:
        """
        Return ``amount`` as whole cents within the USD contribution limits.

        Raises:
            ValueError: If the amount is not whole cents or is out of range.
        """
        try:
            amount_decimal = Decimal(str(amount))
        except ArithmeticError, TypeError, ValueError:
            raise ValueError("Invalid amount") from None

        if (
            not amount_decimal.is_finite()
            or amount_decimal != amount_decimal.to_integral_value()
        ):
            raise ValueError("Invalid amount")

        amount_cents = int(amount_decimal)
        if (
            amount_cents < MINIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_USD_CENTS
            or amount_cents > MAXIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_USD_CENTS
        ):
            min_dollars = MINIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_USD_CENTS / 100
            raise ValueError(f"Invalid amount. Minimum is ${min_dollars:.2f}")

        return amount_cents

    def submit_daf_transfer(
        self, user: User, origin_fund_id: str, total_amount_cents: int
    ) -> str | None:
        """
        Move ``total_amount_cents`` from the donor's fund to the ResearchHub
        Charitable Fund in Endaoment and return the transfer ID.

        The transfer knows nothing about proposals or pools: staff later grant
        the dollars to the right nonprofit by hand.

        Raises:
            ValueError: If the donor has no Endaoment account or the transfer
                fails.
        """
        try:
            transfer_result = self.endaoment_service.transfer_to_researchhub_fund(
                user=user,
                origin_fund_id=origin_fund_id,
                amount_cents=total_amount_cents,
            )
        except EndaomentAccount.DoesNotExist:
            raise ValueError("Endaoment account not connected") from None
        except Exception:
            logger.exception("Failed to create Endaoment grant")
            raise ValueError("Failed to submit Endaoment grant") from None

        return transfer_result.get("id")

    def _refund_contribution_debit(
        self,
        fundraise: Fundraise,
        user: User,
        debit: Balance,
        purchase_ct: ContentType,
        bounty_fee_ct: ContentType,
    ) -> bool:
        """Refund a single debit entry. Returns True on success, False on failure."""
        try:
            debit_amount = Decimal(debit.amount)
        except ArithmeticError, TypeError, ValueError:
            logger.error("Invalid contribution balance amount for row %s", debit.id)
            return False

        if not debit_amount.is_finite() or debit_amount > 0:
            logger.error(
                "Refusing to refund non-debit contribution balance row %s", debit.id
            )
            return False
        if debit_amount == 0:
            return True

        refund_amount = -debit_amount
        if debit.content_type == purchase_ct:
            return fundraise.escrow.refund(
                user,
                refund_amount,
                is_locked=debit.is_locked,
                lock_type=debit.lock_type,
            )

        if debit.content_type == bounty_fee_ct:
            return self._refund_fee(user, debit, refund_amount)

        logger.error(
            "Unsupported contribution debit content type %s for row %s",
            debit.content_type_id,
            debit.id,
        )
        return False

    def _refund_fee(self, user: User, debit: Balance, abs_amount: Decimal) -> bool:
        """Refund a fee debit from the revenue account. Returns True on success."""
        rh_revenue_account = User.objects.get_revenue_account()
        fee_object = BountyFee.objects.get(id=debit.object_id)
        distribution = create_bounty_refund_distribution(abs_amount)
        distributor = Distributor(
            distribution,
            user,
            fee_object,
            time.time(),
            giver=rh_revenue_account,
            is_locked=debit.is_locked,
            lock_type=debit.lock_type,
        )
        record = distributor.distribute()
        return record.distributed_status != "FAILED"

    def _reverse_pool_sourced_contribution(
        self,
        fundraise: Fundraise,
        distribution: FundingDistribution,
    ) -> bool:
        """
        Return a pool-sourced escrow slice to the FundingPool.
        """
        try:
            amount = Decimal(str(distribution.amount))
        except ArithmeticError, TypeError, ValueError:
            logger.error(
                "Invalid funding distribution amount for distribution %s",
                distribution.id,
            )
            return False

        if not amount.is_finite() or amount <= 0:
            logger.error(
                "Refusing to reverse non-positive funding distribution %s",
                distribution.id,
            )
            return False

        if not fundraise.escrow_id:
            logger.error(
                "Fundraise %s has no escrow for pool reverse of distribution %s",
                fundraise.id,
                distribution.id,
            )
            return False

        pool = FundingPool.objects.select_for_update().get(id=distribution.pool_id)
        escrow = Escrow.objects.select_for_update().get(id=fundraise.escrow_id)

        if amount > escrow.amount_holding:
            logger.error(
                "Insufficient escrow holding to reverse distribution %s "
                "(amount=%s, holding=%s)",
                distribution.id,
                amount,
                escrow.amount_holding,
            )
            return False

        if amount > pool.amount_distributed:
            logger.error(
                "Insufficient pool distributed to reverse distribution %s "
                "(amount=%s, distributed=%s)",
                distribution.id,
                amount,
                pool.amount_distributed,
            )
            return False

        escrow.amount_holding -= amount
        escrow.save(update_fields=["amount_holding", "updated_date"])

        cached_escrow = fundraise._state.fields_cache.get("escrow")
        if cached_escrow is not None:
            cached_escrow.amount_holding = escrow.amount_holding

        pool.amount_holding += amount
        pool.amount_distributed -= amount
        pool.save(
            update_fields=["amount_holding", "amount_distributed", "updated_date"]
        )

        distribution.status = FundingDistribution.REVERSED
        distribution.save(update_fields=["status", "updated_date"])

        return True

    def refund_rsc_contributions(self, fundraise: Fundraise) -> bool:
        """
        Refund all RSC contributions from escrow back to contributors.
        Also refunds the fees that were deducted when creating contributions.
        Preserves the locked/unlocked status of the original funds.
        Each refunded contribution moves from PAID to REFUNDED, so contributions
        refunded by an earlier close are skipped after a reopen.
        Returns True if all refunds successful, False if any fail.
        """
        purchase_ct = ContentType.objects.get_for_model(Purchase)
        bounty_fee_ct = ContentType.objects.get_for_model(BountyFee)

        for contribution in fundraise.purchases.filter(paid_status=Purchase.PAID):
            pool_distribution = (
                FundingDistribution.objects.filter(
                    fundraise_purchase=contribution,
                    status=FundingDistribution.APPLIED,
                )
                .select_related("pool")
                .first()
            )
            if pool_distribution is not None:
                if not self._reverse_pool_sourced_contribution(
                    fundraise, pool_distribution
                ):
                    return False
            else:
                for debit in Balance.objects.filter(purchase=contribution):
                    if not self._refund_contribution_debit(
                        fundraise, contribution.user, debit, purchase_ct, bounty_fee_ct
                    ):
                        return False

            contribution.paid_status = Purchase.REFUNDED
            contribution.save(update_fields=["paid_status", "updated_date"])

        return True

    def refund_usd_contributions(self, fundraise: Fundraise) -> bool:
        """
        Mark all USD contributions as refunded/cancelled.
        Actual refunds are handled externally via Endaoment.

        Allocations from a funding pool go back to the pool, not to the donor,
        so they get RETURNED_TO_POOL and must not be refunded through Endaoment.
        """
        for usd_contribution in fundraise.usd_contributions.filter(is_refunded=False):
            usd_contribution.mark_refunded()

        return True

    def complete_fundraise(self, fundraise: Fundraise) -> None:
        """
        Complete a fundraise and payout funds to the recipient.
        Only works if the fundraise is in OPEN status and has escrow RSC or
        non-refunded USD contributions (paid out by staff, outside the escrow),
        so a USD-only fundraise just settles its empty escrow.
        Marks any APPLIED FundingDistribution rows as SETTLED after payout.

        Args:
            fundraise: The fundraise to complete

        Raises:
            ValueError: If fundraise is not open or has no funds to payout
            RuntimeError: If payout fails
        """
        with transaction.atomic():
            # Lock the same row contribution creation locks, then refresh the
            # caller's instance so validation and payout use current state.
            Fundraise.objects.select_for_update().only("id").get(id=fundraise.id)
            fundraise.refresh_from_db()

            if fundraise.status != Fundraise.OPEN:
                raise ValueError("Fundraise is not open")

            if not fundraise.escrow_id:
                raise ValueError("Fundraise has no funds to payout")

            escrow = Escrow.objects.select_for_update().get(id=fundraise.escrow_id)
            if escrow.amount_holding > 0:
                if not fundraise.payout_funds():
                    raise RuntimeError("Failed to payout funds")
            elif fundraise.usd_contributions.not_refunded().exists():
                # Settle the empty escrow so payout activity is recorded for the
                # USD contributions, as it is for mixed fundraises.
                escrow.status = Escrow.PAID
                escrow.save(update_fields=["status", "updated_date"])
            else:
                raise ValueError("Fundraise has no funds to payout")

            FundingDistribution.objects.filter(
                target_fundraise=fundraise,
                status=FundingDistribution.APPLIED,
            ).update(
                status=FundingDistribution.SETTLED,
                updated_date=timezone.now(),
            )

            fundraise.status = Fundraise.COMPLETED
            fundraise.save()

        # Process referral bonuses (outside transaction to not block payout on failure)
        try:
            self.referral_bonus_service.process_fundraise_completion(fundraise)
        except Exception:
            logger.exception("Failed to process referral bonuses")

    def close_fundraise(self, fundraise: Fundraise) -> bool:
        """
        Close a fundraise and refund all contributions to their contributors.
        Also refunds the fees that were deducted when creating contributions.
        Only works if the fundraise is in OPEN status.
        Returns True if successful, False otherwise.
        """
        with transaction.atomic():
            Fundraise.objects.select_for_update().only("id").get(id=fundraise.id)
            fundraise.refresh_from_db()

            # Check if fundraise can be closed (must be open)
            if fundraise.status != Fundraise.OPEN:
                return False

            # Refund RSC contributions
            if not self.refund_rsc_contributions(fundraise):
                # Returning from an atomic block normally commits. Explicitly
                # roll back earlier refunds so retrying cannot refund them twice.
                transaction.set_rollback(True)
                return False

            # Refund USD contributions
            if not self.refund_usd_contributions(fundraise):
                transaction.set_rollback(True)
                return False

            # Update fundraise status
            fundraise.status = Fundraise.CLOSED
            fundraise.save()

            if fundraise.escrow_id:
                escrow = Escrow.objects.select_for_update().get(id=fundraise.escrow_id)
                escrow.status = Escrow.CANCELLED
                escrow.save(update_fields=["status", "updated_date"])

            return True

    def reopen_fundraise(self, fundraise: Fundraise, duration_days: int) -> None:
        """
        Reopen a fundraise and set its end date `duration_days` days from now.
        Rejects COMPLETED fundraises because funds have already been paid out.
        Contributions refunded by an earlier close stay refunded (RSC purchases
        stay REFUNDED, USD contributions stay is_refunded/CANCELLED) because that
        money has already gone back to the contributors.

        Raises:
            ValueError: If fundraise is completed or duration_days is not a
                positive integer.
        """
        if not isinstance(duration_days, int) or duration_days <= 0:
            raise ValueError("duration_days must be a positive integer")

        with transaction.atomic():
            Fundraise.objects.select_for_update().only("id").get(id=fundraise.id)
            fundraise.refresh_from_db()

            if fundraise.status == Fundraise.COMPLETED:
                raise ValueError("Cannot reopen a completed fundraise")

            fundraise.status = Fundraise.OPEN
            fundraise.end_date = timezone.now() + timedelta(days=duration_days)
            fundraise.save()

            if fundraise.escrow_id:
                escrow = Escrow.objects.select_for_update().get(id=fundraise.escrow_id)
                if escrow.status == Escrow.CANCELLED:
                    escrow.status = Escrow.PENDING
                    escrow.save(update_fields=["status", "updated_date"])

    def export_usd_contributions(self, fundraise: Fundraise) -> list[list]:
        """
        Return all USD contributions for a given fundraise as rows for CSV export.
        Note: CSV headers are available in `USD_CONTRIBUTION_CSV_HEADERS`.
        """
        nonprofit_org = fundraise.get_nonprofit_org()
        nonprofit_name = nonprofit_org.name if nonprofit_org else ""

        document = fundraise.unified_document.get_document()
        document_title = document.title if document else ""

        contributions = (
            fundraise.usd_contributions.all()
            .select_related(
                "user",
                "source_contribution__funding_pool__grant__unified_document",
            )
            .order_by("created_date")
        )
        rfp_titles: dict[int, str] = {}

        rows = []
        for c in contributions.iterator():
            amount_usd = c.amount_cents / 100
            fee_usd = c.fee_cents / 100
            net_usd = (c.amount_cents - c.fee_cents) / 100
            contributor_name = f"{c.user.first_name} {c.user.last_name}".strip()
            rfp_title = ""
            if c.source_contribution_id:
                pool = c.source_contribution.funding_pool
                if pool.id not in rfp_titles:
                    rfp_document = pool.grant.unified_document.get_document()
                    rfp_titles[pool.id] = rfp_document.title if rfp_document else ""
                rfp_title = rfp_titles[pool.id]

            rows.append(
                [
                    fundraise.id,
                    fundraise.status,
                    fundraise.goal_amount,
                    document_title,
                    nonprofit_name,
                    c.id,
                    contributor_name,
                    c.user.email,
                    f"{amount_usd:.2f}",
                    f"{fee_usd:.2f}",
                    f"{net_usd:.2f}",
                    c.origin_fund_id,
                    c.destination_org_id,
                    c.endaoment_transfer_id or "",
                    c.created_date.strftime("%Y-%m-%d %H:%M:%S"),
                    c.status,
                    c.is_refunded,
                    c.source_contribution_id or "",
                    rfp_title,
                ]
            )

        return rows
