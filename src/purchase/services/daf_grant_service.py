from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import get_random_string
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError

from purchase.endaoment.service import EndaomentService
from purchase.models import (
    DafGrant,
    FundingPool,
    Fundraise,
    UsdFundraiseContribution,
)
from purchase.related_models.constants import USD_FUNDRAISE_FEE_PERCENT
from purchase.related_models.daf_grant_model import get_receiving_fund_id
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

    def __init__(
        self,
        fundraise_service: FundraiseService | None = None,
        endaoment_service: EndaomentService | None = None,
    ) -> None:
        """Configure the services that pledge and record grants."""
        self.fundraise_service = fundraise_service or FundraiseService()
        self.endaoment_service = endaoment_service or EndaomentService()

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
            self._validate_fundraise(user, fundraise)
        else:
            self._validate_funding_pool(funding_pool)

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
        Mark that the donor recommended the grant, pledge it at Endaoment so it
        is received once it lands, and follow the proposal.
        """
        with transaction.atomic():
            grant = self._update_status(
                grant, (DafGrant.Status.STARTED,), DafGrant.Status.RECOMMENDED
            )
            grant.pledge_id = self.endaoment_service.pledge_daf_grant(
                User.objects.get_foundation_account(),
                receiving_fund_id=get_receiving_fund_id(),
                amount_cents=grant.amount_cents + grant.fee_cents,
                idempotency_key=grant.reference_code,
                donor_identity={
                    "firstName": donor["first_name"],
                    "lastName": donor["last_name"],
                    "email": grant.user.email,
                    "address": {"line1": donor["address_line1"], "city": donor["city"]},
                },
            )["id"]
            grant.save(update_fields=["pledge_id", "updated_date"])

        document = grant.unified_document.get_document()
        Follow.objects.get_or_create(
            user_id=grant.user_id,
            object_id=document.id,
            content_type=ContentType.objects.get_for_model(document),
        )
        return grant

    def cancel_grant(self, grant: DafGrant) -> DafGrant:
        """Withdraw a grant the donor did not send, cancelling its pledge."""
        with transaction.atomic():
            grant = self._update_status(
                grant, DafGrant.OPEN_STATUSES, DafGrant.Status.CANCELLED
            )
            if grant.pledge_id:
                self.endaoment_service.cancel_pledge(
                    User.objects.get_foundation_account(), grant.pledge_id
                )
        return grant

    def receive_grant(self, grant: DafGrant) -> DafGrant:
        """
        Record the contribution to the proposal or RFP pool once Endaoment has
        received the grant.
        """
        with transaction.atomic():
            grant = self._update_status(
                grant, DafGrant.OPEN_STATUSES, DafGrant.Status.RECEIVED
            )
            grant.contribution = UsdFundraiseContribution.objects.create(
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
            grant.save(update_fields=["contribution", "updated_date"])
            self.fundraise_service.announce_usd_contribution(grant.contribution)

        return grant

    def receive_completed_grants(self) -> None:
        """Receive every open grant whose Endaoment pledge has completed."""
        activities = self.endaoment_service.get_fund_activity(
            User.objects.get_foundation_account(), get_receiving_fund_id()
        )
        completed_pledge_ids = [
            activity["pledgeId"]
            for activity in activities
            if activity["type"] == "cash_donation_pledge"
            and activity["outcome"] == "Success"
        ]
        for grant in DafGrant.objects.filter(
            pledge_id__in=completed_pledge_ids, status__in=DafGrant.OPEN_STATUSES
        ):
            self.receive_grant(grant)

    def _validate_fundraise(self, user: User, fundraise: Fundraise) -> None:
        """
        Check the proposal's fundraise can take a DAF gift from the donor.

        Raises:
            ValidationError: If the fundraise is closed or has no nonprofit.
        """
        is_valid, error = self.fundraise_service.validate_fundraise_for_contribution(
            fundraise, user
        )
        if not is_valid:
            raise ValidationError(error)

        nonprofit_org = fundraise.get_nonprofit_org()
        if not nonprofit_org or not nonprofit_org.endaoment_org_id:
            raise ValidationError("Fundraise nonprofit org is not configured")

    def _validate_funding_pool(self, funding_pool: FundingPool) -> None:
        """
        Check the RFP's funding pool can take a DAF gift.

        Raises:
            ValidationError: If the pool is closed or does not accept DAF gifts.
        """
        if not funding_pool.is_valid_for_contribution:
            raise ValidationError("Funding pool is not open")
        if not funding_pool.accepts_daf:
            raise ValidationError(
                "This funding pool does not accept donor-advised fund gifts"
            )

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
