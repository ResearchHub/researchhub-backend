import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    """Store each coin once per RFP, with that RFP's amount.

    The table only caches what Donate.gg reports, and the next pass reads it
    again, so it is recreated rather than converted.
    """

    dependencies = [
        ("purchase", "0071_donate_gg_coin"),
    ]

    operations = [
        migrations.DeleteModel(name="DonateGgCoin"),
        migrations.CreateModel(
            name="DonateGgCoin",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("created_date", models.DateTimeField(auto_now_add=True)),
                ("updated_date", models.DateTimeField(auto_now=True)),
                ("chain_id", models.IntegerField()),
                ("address", models.CharField(max_length=128)),
                ("name", models.CharField(max_length=255, null=True)),
                ("symbol", models.CharField(max_length=64, null=True)),
                (
                    "raised_usd",
                    models.DecimalField(decimal_places=6, default=0, max_digits=19),
                ),
                (
                    "hidden",
                    models.BooleanField(
                        db_comment="A moderator hid this coin; its money shows as unnamed",
                        default=False,
                    ),
                ),
                (
                    "funding_pool",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="donate_gg_coins",
                        to="purchase.fundingpool",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("funding_pool", "chain_id", "address"),
                        name="unique_donate_gg_coin_per_pool",
                    )
                ],
            },
        ),
    ]
