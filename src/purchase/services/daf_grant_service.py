from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import get_random_string
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError

from analytics.tasks import track_revenue_event
from purchase.models import (
    DafGrant,
    FundingPool,
    Fundraise,
    UsdFundraiseContribution,
)
from purchase.related_models.constants import USD_FUNDRAISE_FEE_PERCENT
from purchase.related_models.constants.currency import USD
from purchase.services.fundraise_notification_service import (
    FundraiseNotificationService,
)
from purchase.services.fundraise_service import FundraiseService
from user.models import User
from user.related_models.follow_model import Follow

REFERENCE_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


class DafGrantConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "This DAF grant's status has already changed."
    default_code = "daf_grant_conflict"


class DafGrantService:
    """Records grants donors recommend from DAFs held outside Endaoment."""

    def __init__(self) -> None:
        """Configure the services that validate and announce gifts."""
        self.fundraise_service = FundraiseService()
        self.notification_service = FundraiseNotificationService()

    def start_grant(
        self,
        user: User,
        amount_cents: int,
        sponsor: str,
        fundraise: Fundraise | None = None,
        funding_pool: FundingPool | None = None,
    ) -> DafGrant:
        """
        Open a pending grant to a proposal or RFP for the donor to quote,
        reusing their unsent one.

        Raises:
            ValidationError: If the fundraise or funding pool cannot take the gift.
        """
        if fundraise:
            is_valid, error = (
                self.fundraise_service.validate_fundraise_for_contribution(
                    fundraise, user
                )
            )
            if not is_valid:
                raise ValidationError(error)
            nonprofit_org = fundraise.get_nonprofit_org()
            if not nonprofit_org or not nonprofit_org.endaoment_org_id:
                raise ValidationError("Fundraise nonprofit org is not configured")
        elif not (funding_pool.is_valid_for_contribution and funding_pool.accepts_daf):
            raise ValidationError(
                "This funding pool does not accept donor-advised fund gifts"
            )

        grant, _ = DafGrant.objects.get_or_create(
            user=user,
            fundraise=fundraise,
            funding_pool=funding_pool,
            amount_cents=amount_cents,
            sponsor=sponsor,
            status=DafGrant.Status.STARTED,
            defaults={
                "fee_cents": amount_cents * USD_FUNDRAISE_FEE_PERCENT // 100,
                "reference_code": f"RH-{get_random_string(6, REFERENCE_CODE_ALPHABET)}",
            },
        )
        return grant

    def confirm_grant(self, grant: DafGrant, donor: dict[str, str]) -> DafGrant:
        """
        Mark that the donor recommended the grant, save the name and address
        they gave, and follow the proposal or RFP.
        """
        grant = self._update_status(
            grant, (DafGrant.Status.STARTED,), DafGrant.Status.RECOMMENDED, **donor
        )
        document = grant.unified_document.get_document()
        Follow.objects.get_or_create(
            user_id=grant.user_id,
            object_id=document.id,
            content_type=ContentType.objects.get_for_model(document),
        )
        return grant

    def cancel_grant(self, grant: DafGrant) -> DafGrant:
        """Withdraw a grant the donor did not send."""
        return self._update_status(
            grant, DafGrant.OPEN_STATUSES, DafGrant.Status.CANCELLED
        )

    def receive_grant(self, grant: DafGrant) -> DafGrant:
        """
        Record the contribution to the proposal or RFP pool once Endaoment has
        received the grant, then track its fee and notify the authors.
        """
        with transaction.atomic():
            grant = self._update_status(
                grant, DafGrant.OPEN_STATUSES, DafGrant.Status.RECEIVED
            )
            contribution = UsdFundraiseContribution.objects.create(
                user_id=grant.user_id,
                fundraise=grant.fundraise,
                funding_pool=grant.funding_pool,
                amount_cents=grant.amount_cents,
                fee_cents=grant.fee_cents,
                origin_fund_id=f"daf:{grant.sponsor}:{grant.reference_code}",
                destination_org_id=(
                    grant.fundraise.get_nonprofit_org().endaoment_org_id
                    if grant.fundraise
                    else ""
                ),
            )
            grant.contribution = contribution
            grant.save(update_fields=["contribution", "updated_date"])

            transaction.on_commit(
                lambda: track_revenue_event.apply_async(
                    kwargs={
                        "user_id": grant.user_id,
                        "revenue_type": "FUNDRAISE_CONTRIBUTION_FEE_USD"
                        if grant.fundraise
                        else "FUNDING_POOL_DAF_FEE_USD",
                        "rsc_revenue": "0",
                        "usd_revenue": str(grant.fee_cents / 100.0),
                        "transaction_method": "OFF_CHAIN",
                    },
                    priority=1,
                ),
                robust=True,
            )
            transaction.on_commit(
                lambda: (
                    self.notification_service.notify_contribution_authors(
                        contribution.id, USD
                    )
                    if grant.fundraise
                    else self.notification_service.notify_grant_authors_usd(
                        contribution.id
                    )
                ),
                robust=True,
            )

        return grant

    def _update_status(
        self,
        grant: DafGrant,
        allowed_statuses: tuple[DafGrant.Status, ...],
        new_status: DafGrant.Status,
        **fields: str,
    ) -> DafGrant:
        """
        Move the grant to ``new_status``, saving ``fields`` with it, if it is
        still in ``allowed_statuses``.

        Raises:
            DafGrantConflict: If the grant has already moved on.
        """
        updated_count = DafGrant.objects.filter(
            id=grant.id, status__in=allowed_statuses
        ).update(status=new_status, updated_date=timezone.now(), **fields)
        if not updated_count:
            raise DafGrantConflict

        grant.refresh_from_db()
        return grant
