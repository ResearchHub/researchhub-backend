from django.db import models

from utils.models import DefaultModel


class DafGrantPledge(DefaultModel):
    """
    A donor's statement that they recommended a grant from a donor-advised fund
    held outside Endaoment (Fidelity, Schwab, Vanguard, ...) for a fundraise.

    The grant goes to Endaoment for the ResearchHub Charitable Fund with
    `reference_code` in its purpose line. Until staff confirm the money arrived,
    the pledge is visible only to its donor: it never counts toward a
    fundraise's amount raised, contributor list or feed. Marking it received
    creates the `UsdFundraiseContribution` that does.
    """

    class Status(models.TextChoices):
        # Reference code issued; the donor hasn't said they sent the grant yet.
        STARTED = "STARTED", "STARTED"
        # The donor says they recommended the grant at their DAF provider.
        PENDING = "PENDING", "PENDING"
        # Staff matched the grant in the ResearchHub fund; it now counts.
        RECEIVED = "RECEIVED", "RECEIVED"
        CANCELLED = "CANCELLED", "CANCELLED"

    class Provider(models.TextChoices):
        FIDELITY = "FIDELITY", "Fidelity Charitable"
        SCHWAB = "SCHWAB", "Schwab DAFgiving360"
        VANGUARD = "VANGUARD", "Vanguard Charitable"
        NPT = "NPT", "National Philanthropic Trust"
        OTHER = "OTHER", "Another provider"

    user = models.ForeignKey(
        "user.User",
        on_delete=models.CASCADE,
        related_name="daf_grant_pledges",
    )
    fundraise = models.ForeignKey(
        "purchase.Fundraise",
        on_delete=models.CASCADE,
        related_name="daf_grant_pledges",
    )
    provider = models.CharField(max_length=16, choices=Provider.choices)
    amount_cents = models.IntegerField(help_text="Amount for the fundraise, in cents")
    fee_cents = models.IntegerField(help_text="Platform fee on top, in cents")
    reference_code = models.CharField(
        max_length=16,
        unique=True,
        help_text="Code the donor puts in the grant purpose so staff can match it",
    )
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.STARTED,
    )
    confirmed_date = models.DateTimeField(null=True, blank=True)
    received_date = models.DateTimeField(null=True, blank=True)
    cancelled_date = models.DateTimeField(null=True, blank=True)
    contribution = models.OneToOneField(
        "purchase.UsdFundraiseContribution",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="daf_grant_pledge",
        help_text="The contribution created when the grant was received",
    )

    class Meta:
        indexes = [
            models.Index(fields=["user", "fundraise"]),
            models.Index(fields=["status"]),
        ]

    @property
    def grant_amount_cents(self) -> int:
        """What the donor recommends from their DAF: amount plus fee."""
        return self.amount_cents + self.fee_cents
