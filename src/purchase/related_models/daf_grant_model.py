from typing import TYPE_CHECKING

from django.conf import settings
from django.db import models

from utils.models import DefaultModel

if TYPE_CHECKING:
    from researchhub_document.models import ResearchhubUnifiedDocument


class DafGrant(DefaultModel):
    """
    A grant a donor recommends from a DAF held outside Endaoment, to a
    proposal's ``fundraise`` or an RFP's ``funding_pool``.

    The donor's sponsor pays Endaoment, which credits the ResearchHub
    Charitable Fund. The grant stays pending until staff see the money land,
    and receiving it records the ``contribution``.
    """

    class Sponsor(models.TextChoices):
        FIDELITY_CHARITABLE = "FIDELITY_CHARITABLE", "Fidelity Charitable"
        SCHWAB_DAFGIVING360 = "SCHWAB_DAFGIVING360", "Schwab DAFgiving360"
        VANGUARD_CHARITABLE = "VANGUARD_CHARITABLE", "Vanguard Charitable"
        NATIONAL_PHILANTHROPIC_TRUST = (
            "NATIONAL_PHILANTHROPIC_TRUST",
            "National Philanthropic Trust",
        )
        GOLDMAN_SACHS = "GOLDMAN_SACHS", "Goldman Sachs Philanthropy Fund"
        SILICON_VALLEY_CF = "SILICON_VALLEY_CF", "Silicon Valley Community Foundation"
        MORGAN_STANLEY_GIFT = "MORGAN_STANLEY_GIFT", "Morgan Stanley GIFT"
        AMERICAN_ENDOWMENT_FOUNDATION = (
            "AMERICAN_ENDOWMENT_FOUNDATION",
            "American Endowment Foundation",
        )
        REN = "REN", "Ren"
        NATIONAL_CHRISTIAN_FOUNDATION = (
            "NATIONAL_CHRISTIAN_FOUNDATION",
            "National Christian Foundation",
        )
        BANK_OF_AMERICA = "BANK_OF_AMERICA", "Bank of America Charitable Gift Fund"
        JEWISH_COMMUNAL_FUND = "JEWISH_COMMUNAL_FUND", "Jewish Communal Fund"
        RAYMOND_JAMES_CHARITABLE = (
            "RAYMOND_JAMES_CHARITABLE",
            "Raymond James Charitable",
        )
        US_CHARITABLE_GIFT_TRUST = (
            "US_CHARITABLE_GIFT_TRUST",
            "U.S. Charitable Gift Trust",
        )
        DAFFY = "DAFFY", "Daffy"
        OTHER = "OTHER", "Other"

    class Status(models.TextChoices):
        STARTED = "STARTED", "Started"
        RECOMMENDED = "RECOMMENDED", "Recommended"
        RECEIVED = "RECEIVED", "Received"
        CANCELLED = "CANCELLED", "Cancelled"

    OPEN_STATUSES = (Status.STARTED, Status.RECOMMENDED)

    user = models.ForeignKey(
        "user.User",
        on_delete=models.CASCADE,
        related_name="daf_grants",
    )
    fundraise = models.ForeignKey(
        "purchase.Fundraise",
        on_delete=models.CASCADE,
        related_name="daf_grants",
        null=True,
        blank=True,
    )
    funding_pool = models.ForeignKey(
        "purchase.FundingPool",
        on_delete=models.CASCADE,
        related_name="daf_grants",
        null=True,
        blank=True,
    )
    amount_cents = models.IntegerField(help_text="Gift amount in cents")
    fee_cents = models.IntegerField(help_text="9% fee in cents")
    sponsor = models.CharField(choices=Sponsor.choices, max_length=32)
    reference_code = models.CharField(
        max_length=16,
        unique=True,
        db_comment="Code the donor puts in the grant purpose so staff can match it",
    )
    status = models.CharField(
        choices=Status.choices,
        default=Status.STARTED,
        max_length=16,
    )
    first_name = models.CharField(
        max_length=150,
        blank=True,
        db_comment="Name on the donor's DAF account, given on confirm",
    )
    last_name = models.CharField(max_length=150, blank=True)
    address_line1 = models.CharField(
        max_length=255,
        blank=True,
        db_comment="Donor's address, which Endaoment needs to pledge the grant",
    )
    city = models.CharField(max_length=150, blank=True)
    contribution = models.OneToOneField(
        "purchase.UsdFundraiseContribution",
        on_delete=models.PROTECT,
        related_name="daf_grant",
        null=True,
        blank=True,
        db_comment="Contribution recorded when the grant was received",
    )

    class Meta:
        ordering = ["-created_date"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(fundraise__isnull=False, funding_pool__isnull=True)
                    | models.Q(fundraise__isnull=True, funding_pool__isnull=False)
                ),
                name="daf_grant_fundraise_xor_funding_pool",
            ),
            models.UniqueConstraint(
                fields=["user", "fundraise", "amount_cents", "sponsor"],
                condition=models.Q(status="STARTED"),
                name="daf_grant_one_started_per_fundraise_gift",
            ),
            models.UniqueConstraint(
                fields=["user", "funding_pool", "amount_cents", "sponsor"],
                condition=models.Q(status="STARTED"),
                name="daf_grant_one_started_per_funding_pool_gift",
            ),
        ]

    @property
    def unified_document(self) -> ResearchhubUnifiedDocument:
        """The proposal or RFP the grant funds."""
        return (self.fundraise or self.funding_pool.grant).unified_document

    @property
    def grant_purpose(self) -> str:
        """The purpose line Endaoment needs to route the grant to our fund."""
        fund_id = settings.ENDAOMENT_RH_FUND_IDS[settings.BASE_MAINNET_CHAIN_ID]
        return (
            "For further credit to ResearchHub Charitable Fund "
            f"(ID: {fund_id}) {self.reference_code}"
        )
