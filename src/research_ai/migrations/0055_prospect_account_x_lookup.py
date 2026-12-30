from django.db import migrations, models


def mark_found_accounts(apps, schema_editor):
    """Accounts a run added came from their own posts, so X knows them."""
    account = apps.get_model("research_ai", "ProspectWatchlistAccount")
    account.objects.filter(source="found").update(x_status="found")


class Migration(migrations.Migration):

    dependencies = [
        ("research_ai", "0054_prospect_signals"),
    ]

    operations = [
        migrations.AddField(
            model_name="prospectwatchlistaccount",
            name="bio",
            field=models.TextField(blank=True, default=""),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="prospectwatchlistaccount",
            name="x_status",
            field=models.CharField(
                choices=[
                    ("unchecked", "Not looked up yet"),
                    ("found", "Found on X"),
                    ("not_found", "Not found on X"),
                ],
                db_comment="Whether X knows the handle: not_found when it is mistyped, renamed or suspended. Runs do not read not_found accounts.",
                default="unchecked",
                max_length=16,
            ),
        ),
        migrations.RunPython(mark_found_accounts, migrations.RunPython.noop),
    ]
