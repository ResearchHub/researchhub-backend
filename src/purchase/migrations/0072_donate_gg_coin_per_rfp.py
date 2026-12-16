import django.db.models.deletion
from django.db import migrations, models


def clear_coins(apps, schema_editor):
    # The rows only cache what Donate.gg reports, per coin rather than per
    # RFP; the next pass reads them again.
    apps.get_model("purchase", "DonateGgCoin").objects.all().delete()


class Migration(migrations.Migration):
    """Store each coin once per RFP, with that RFP's amount."""

    dependencies = [
        ("purchase", "0071_donate_gg_coin"),
    ]

    operations = [
        migrations.RunPython(clear_coins, migrations.RunPython.noop),
        migrations.RemoveConstraint(
            model_name="donateggcoin", name="unique_donate_gg_coin"
        ),
        migrations.RemoveField(model_name="donateggcoin", name="funding_pools"),
        migrations.RemoveField(model_name="donateggcoin", name="research_rfp_count"),
        migrations.RenameField(
            model_name="donateggcoin",
            old_name="research_raised_usd",
            new_name="raised_usd",
        ),
        migrations.AddField(
            model_name="donateggcoin",
            name="funding_pool",
            # The table is empty here, so no row takes this default.
            field=models.ForeignKey(
                default=0,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="donate_gg_coins",
                to="purchase.fundingpool",
            ),
            preserve_default=False,
        ),
        migrations.AddConstraint(
            model_name="donateggcoin",
            constraint=models.UniqueConstraint(
                fields=("funding_pool", "chain_id", "address"),
                name="unique_donate_gg_coin_per_pool",
            ),
        ),
    ]
