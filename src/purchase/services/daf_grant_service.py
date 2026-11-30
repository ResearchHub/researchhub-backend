from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import get_random_string
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError

from purchase.models import DafGrant, Fundraise, UsdFundraiseContribution
from purchase.related_models.constants import USD_FUNDRAISE_FEE_PERCENT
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

    def __init__(self, fundraise_service: FundraiseService | None = None) -> None:
        """Configure the service that records received grants."""
        self.fundraise_service = fundraise_service or FundraiseService()

    def start_grant(
        self, user: User, fundraise: Fundraise, amount_cents: int, sponsor: str
    ) -> DafGrant:
        """
        Open a pending grant for the donor to quote, reusing their unsent one.

        Raises:
            ValidationError: If the fundraise cannot take the gift.
        """
        is_valid, error = self.fundraise_service.validate_fundraise_for_contribution(
            fundraise, user
        )
        if not is_valid:
            raise ValidationError(error)

        nonprofit_org = fundraise.get_nonprofit_org()
        if not nonprofit_org or not nonprofit_org.endaoment_org_id:
            raise ValidationError("Fundraise nonprofit org is not configured")

        grant, _ = DafGrant.objects.get_or_create(
            user=user,
            fundraise=fundraise,
            amount_cents=amount_cents,
            sponsor=sponsor,
            status=DafGrant.Status.STARTED,
            defaults={
                "fee_cents": amount_cents * USD_FUNDRAISE_FEE_PERCENT // 100,
                "reference_code": f"RH-{get_random_string(6, REFERENCE_CODE_ALPHABET)}",
            },
        )
        return grant

    def confirm_grant(self, grant: DafGrant) -> DafGrant:
        """Mark that the donor recommended the grant and follow the proposal."""
        grant = self._update_status(
            grant, (DafGrant.Status.STARTED,), DafGrant.Status.RECOMMENDED
        )
        document = grant.fundraise.unified_document.get_document()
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
        """Record the contribution once Endaoment has received the grant."""
        with transaction.atomic():
            grant = self._update_status(
                grant, DafGrant.OPEN_STATUSES, DafGrant.Status.RECEIVED
            )
            grant.contribution = UsdFundraiseContribution.objects.create(
                user_id=grant.user_id,
                fundraise=grant.fundraise,
                amount_cents=grant.amount_cents,
                fee_cents=grant.fee_cents,
                origin_fund_id=f"daf:{grant.sponsor}:{grant.reference_code}",
                destination_org_id=grant.fundraise.get_nonprofit_org().endaoment_org_id,
            )
            grant.save(update_fields=["contribution", "updated_date"])
            self.fundraise_service.announce_usd_contribution(grant.contribution)

        return grant

    def _update_status(
        self,
        grant: DafGrant,
        allowed_statuses: tuple[DafGrant.Status, ...],
        new_status: DafGrant.Status,
    ) -> DafGrant:
        """
        Move the grant to ``new_status`` if it is still in ``allowed_statuses``.

        Raises:
            DafGrantConflict: If the grant has already moved on.
        """
        updated_count = DafGrant.objects.filter(
            id=grant.id, status__in=allowed_statuses
        ).update(status=new_status, updated_date=timezone.now())
        if not updated_count:
            raise DafGrantConflict

        grant.refresh_from_db()
        return grant
