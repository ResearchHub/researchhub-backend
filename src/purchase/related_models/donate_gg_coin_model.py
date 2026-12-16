from django.db import models

from utils.models import DefaultModel


class DonateGgCoin(DefaultModel):
    """A coin whose fees gave to an RFP through Donate.gg, and how much.

    RFP pages break their Donate.gg total down by these coins.
    """

    funding_pool = models.ForeignKey(
        "purchase.FundingPool",
        on_delete=models.CASCADE,
        related_name="donate_gg_coins",
    )
    chain_id = models.IntegerField()
    address = models.CharField(max_length=128)
    # Donate.gg withholds a name or symbol it will not show.
    name = models.CharField(max_length=255, null=True)
    symbol = models.CharField(max_length=64, null=True)
    # The RFP's share of what the coin gave, settled, as Donate.gg reports it.
    raised_usd = models.DecimalField(max_digits=19, decimal_places=6, default=0)
    hidden = models.BooleanField(
        default=False,
        db_comment="A moderator hid this coin; its money shows as unnamed",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["funding_pool", "chain_id", "address"],
                name="unique_donate_gg_coin_per_pool",
            )
        ]
