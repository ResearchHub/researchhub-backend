from django.db import models

from utils.models import DefaultModel


class DonateGgCoin(DefaultModel):
    """A coin whose fees have funded ResearchHub RFPs through Donate.gg.

    RFP pages break their Donate.gg total down by these coins.
    """

    chain_id = models.IntegerField()
    address = models.CharField(max_length=128)
    # Donate.gg withholds a name or symbol it will not show.
    name = models.CharField(max_length=255, null=True)
    symbol = models.CharField(max_length=64, null=True)
    # What the coin has given to research RFPs, all of them together; Donate.gg
    # does not split it by RFP.
    research_raised_usd = models.DecimalField(
        max_digits=19, decimal_places=6, default=0
    )
    # How many research RFPs, of any partner, the coin has given to. With one,
    # research_raised_usd is what that RFP got from it.
    research_rfp_count = models.PositiveIntegerField(default=0)
    hidden = models.BooleanField(
        default=False,
        db_comment="A moderator hid this coin; its money shows as unnamed",
    )
    funding_pools = models.ManyToManyField(
        "purchase.FundingPool", related_name="donate_gg_coins", blank=True
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["chain_id", "address"], name="unique_donate_gg_coin"
            )
        ]

    @property
    def rfp_raised_usd(self):
        """What its one RFP got from it, or None when it gave to several."""
        return self.research_raised_usd if self.research_rfp_count == 1 else None
