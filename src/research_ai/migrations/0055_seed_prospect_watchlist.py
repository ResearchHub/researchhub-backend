from django.db import migrations
from django.utils import timezone

from research_ai.services.prospect_signals.starting_watchlist import (
    STARTING_WATCHLIST,
)


def seed(apps, schema_editor):
    Account = apps.get_model("research_ai", "ProspectWatchlistAccount")
    known = {handle.lower() for handle in Account.objects.values_list("handle", flat=True)}
    now = timezone.now()
    Account.objects.bulk_create(
        Account(handle=handle, name=name, source="listed", added_at=now)
        for handle, name in STARTING_WATCHLIST
        if handle.lower() not in known
    )


def unseed(apps, schema_editor):
    Account = apps.get_model("research_ai", "ProspectWatchlistAccount")
    Account.objects.filter(
        source="listed", handle__in=[handle for handle, _ in STARTING_WATCHLIST]
    ).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("research_ai", "0054_prospect_signals"),
    ]

    operations = [
        migrations.RunPython(seed, unseed),
    ]
