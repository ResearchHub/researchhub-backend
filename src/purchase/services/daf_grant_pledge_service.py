import logging
import secrets

from django.contrib.contenttypes.models import ContentType
from django.db import IntegrityError, transaction
from django.utils import timezone

from analytics.tasks import track_revenue_event
from purchase.models import DafGrantPledge, Fundraise, UsdFundraiseContribution
from purchase.related_models.constants import (
    MAXIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_USD_CENTS,
    MINIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_USD_CENTS,
    USD_FUNDRAISE_FEE_PERCENT,
)
from purchase.related_models.constants.currency import USD
from purchase.related_models.constants.daf import (
    DAF_GRANT_REFERENCE_ALPHABET,
    DAF_GRANT_REFERENCE_LENGTH,
    DAF_GRANT_REFERENCE_PREFIX,
)
from purchase.services.fundraise_notification_service import (
    FundraiseNotificationService,
)
from purchase.services.fundraise_service import FundraiseService
from user.models import User
from user.related_models.follow_model import Follow

logger = logging.getLogger(__name__)

_REFERENCE_CODE_ATTEMPTS = 5


class DafGrantPledgeService:
    """
    Pledges for grants from donor-advised funds held outside Endaoment.

    A pledge is private to its donor until staff mark it received, which creates
    the `UsdFundraiseContribution` that counts toward the fundraise.
    """

    def __init__(
        self,
        fundraise_service: FundraiseService | None = None,
        notification_service: FundraiseNotificationService | None = None,
    ):
        self.fundraise_service = fundraise_service or FundraiseService()
        self.notification_service = (
            notification_service or FundraiseNotificationService()
        )

    def start_pledge(
        self,
        user: User,
        fundraise: Fundraise,
        amount_cents: int,
        provider: str,
    ) -> tuple[DafGrantPledge | None, str | None]:
        """
        Issue a reference code for a grant the donor is about to recommend.

        Reuses the donor's unconfirmed pledge for the same fundraise, provider
        and amount, so going back and forth in the form keeps one code.
        """
        if provider not in DafGrantPledge.Provider.values:
            return None, "Unknown DAF provider"

        if (
            amount_cents < MINIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_USD_CENTS
            or amount_cents > MAXIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_USD_CENTS
        ):
            min_dollars = MINIMUM_FUNDRAISE_CONTRIBUTION_AMOUNT_USD_CENTS / 100
            return None, f"Invalid amount. Minimum is ${min_dollars:.2f}"

        is_valid, error = self.fundraise_service.validate_fundraise_for_contribution(
            fundraise, user
        )
        if not is_valid:
            return None, error

        nonprofit_org = fundraise.get_nonprofit_org()
        if not nonprofit_org or not nonprofit_org.endaoment_org_id:
            return None, "Fundraise nonprofit org is not configured"

        existing = DafGrantPledge.objects.filter(
            user=user,
            fundraise=fundraise,
            provider=provider,
            amount_cents=amount_cents,
            status=DafGrantPledge.Status.STARTED,
        ).first()
        if existing:
            return existing, None

        fee_cents = (amount_cents * USD_FUNDRAISE_FEE_PERCENT) // 100
        for _ in range(_REFERENCE_CODE_ATTEMPTS):
            try:
                with transaction.atomic():
                    pledge = DafGrantPledge.objects.create(
                        user=user,
                        fundraise=fundraise,
                        provider=provider,
                        amount_cents=amount_cents,
                        fee_cents=fee_cents,
                        reference_code=self._new_reference_code(),
                    )
                return pledge, None
            except IntegrityError:
                continue

        logger.error("Could not issue a unique DAF grant reference code")
        return None, "Could not create a reference code. Please try again."

    def confirm_pledge(
        self, user: User, pledge: DafGrantPledge
    ) -> tuple[DafGrantPledge | None, str | None]:
        """The donor says they recommended the grant at their provider."""
        if pledge.user_id != user.id:
            return None, "Not your pledge"
        if pledge.status == DafGrantPledge.Status.PENDING:
            return pledge, None
        if pledge.status != DafGrantPledge.Status.STARTED:
            return None, f"Pledge is {pledge.status.lower()}"

        pledge.status = DafGrantPledge.Status.PENDING
        pledge.confirmed_date = timezone.now()
        pledge.save(update_fields=["status", "confirmed_date", "updated_date"])

        # Like a contribution, the donor follows the proposal from here on.
        document = pledge.fundraise.unified_document.get_document()
        Follow.objects.get_or_create(
            user=user,
            object_id=document.id,
            content_type=ContentType.objects.get_for_model(document),
        )
        return pledge, None

    def cancel_pledge(
        self, user: User, pledge: DafGrantPledge
    ) -> tuple[DafGrantPledge | None, str | None]:
        """The donor withdraws a pledge that hasn't been received."""
        if pledge.user_id != user.id:
            return None, "Not your pledge"
        if pledge.status == DafGrantPledge.Status.CANCELLED:
            return pledge, None
        if pledge.status == DafGrantPledge.Status.RECEIVED:
            return None, "This grant was already received"

        pledge.status = DafGrantPledge.Status.CANCELLED
        pledge.cancelled_date = timezone.now()
        pledge.save(update_fields=["status", "cancelled_date", "updated_date"])
        return pledge, None

    def mark_received(
        self, pledge: DafGrantPledge
    ) -> tuple[DafGrantPledge | None, str | None]:
        """
        Staff matched the grant in the ResearchHub fund. Create the USD
        contribution so it counts toward the fundraise for everyone.
        """
        with transaction.atomic():
            pledge = (
                DafGrantPledge.objects.select_for_update()
                .select_related("fundraise")
                .get(id=pledge.id)
            )
            if pledge.status == DafGrantPledge.Status.RECEIVED:
                return None, "Pledge was already received"
            if pledge.status == DafGrantPledge.Status.CANCELLED:
                return None, "Pledge was cancelled"

            nonprofit_org = pledge.fundraise.get_nonprofit_org()
            contribution = UsdFundraiseContribution.objects.create(
                user_id=pledge.user_id,
                fundraise=pledge.fundraise,
                amount_cents=pledge.amount_cents,
                fee_cents=pledge.fee_cents,
                status=UsdFundraiseContribution.Status.SUBMITTED,
                origin_fund_id=f"daf:{pledge.provider.lower()}:{pledge.reference_code}",
                destination_org_id=(
                    nonprofit_org.endaoment_org_id if nonprofit_org else ""
                ),
            )

            pledge.status = DafGrantPledge.Status.RECEIVED
            pledge.received_date = timezone.now()
            pledge.contribution = contribution
            pledge.save(
                update_fields=[
                    "status",
                    "received_date",
                    "contribution",
                    "updated_date",
                ]
            )

            user_id = pledge.user_id
            fee_dollars = pledge.fee_cents / 100.0
            transaction.on_commit(
                lambda: track_revenue_event.apply_async(
                    (
                        user_id,
                        "FUNDRAISE_CONTRIBUTION_FEE_USD",
                        str(fee_dollars),
                        None,
                        "USD",
                    ),
                    priority=1,
                )
            )
            transaction.on_commit(
                lambda: self.notification_service.notify_contribution_authors(
                    contribution.id, USD
                ),
                robust=True,
            )

        return pledge, None

    @staticmethod
    def _new_reference_code() -> str:
        body = "".join(
            secrets.choice(DAF_GRANT_REFERENCE_ALPHABET)
            for _ in range(DAF_GRANT_REFERENCE_LENGTH)
        )
        return f"{DAF_GRANT_REFERENCE_PREFIX}{body}"
