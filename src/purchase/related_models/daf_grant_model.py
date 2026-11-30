from django.db import models

from utils.models import DefaultModel


class DafGrant(DefaultModel):
    """
    A grant a donor recommends from a DAF held outside Endaoment.

    The donor's sponsor pays Endaoment, which credits the ResearchHub
    Charitable Fund. The grant stays pending until staff see the money land
    and mark it received, which records the ``contribution``.
    """

    class Sponsor(models.TextChoices):
        FIDELITY_CHARITABLE = "FIDELITY_CHARITABLE", "Fidelity Charitable"
        SCHWAB_DAFGIVING360 = "SCHWAB_DAFGIVING360", "Schwab DAFgiving360"
        VANGUARD_CHARITABLE = "VANGUARD_CHARITABLE", "Vanguard Charitable"
        NATIONAL_PHILANTHROPIC_TRUST = (
            "NATIONAL_PHILANTHROPIC_TRUST",
            "National Philanthropic Trust",
        )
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
