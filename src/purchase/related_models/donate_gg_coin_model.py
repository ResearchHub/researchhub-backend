from django.db import models

from utils.models import DefaultModel


class DonateGgCoin(DefaultModel):
    """A coin whose fees have funded ResearchHub RFPs through Donate.gg.

    RFP pages name these coins as where the Donate.gg money came from.
    """

    chain_id = models.IntegerField()
    address = models.CharField(max_length=128)
    # Donate.gg withholds a name or symbol it will not show.
    name = models.CharField(max_length=255, null=True)
    symbol = models.CharField(max_length=64, null=True)
    # What the coin has given to research RFPs, across all of them; Donate.gg
    # does not split it by RFP. It orders an RFP's coins.
    research_raised_usd = models.DecimalField(
        max_digits=19, decimal_places=6, default=0
    )
    censored = models.BooleanField(
        default=False,
        db_comment="A moderator masked this coin's name on ResearchHub",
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
    def display_name(self):
        return mask(self.name) if self.censored else self.name

    @property
    def display_symbol(self):
        return mask(self.symbol) if self.censored else self.symbol


def mask(text):
    """Keep the first character and star the rest: "Word" becomes "W***"."""
    return text[:1] + "*" * (len(text) - 1) if text else text
