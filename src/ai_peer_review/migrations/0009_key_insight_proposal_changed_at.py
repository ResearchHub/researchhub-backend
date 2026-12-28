from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("ai_peer_review", "0008_key_insight_last_proposal_text"),
    ]

    operations = [
        migrations.AddField(
            model_name="proposalkeyinsight",
            name="proposal_changed_at",
            field=models.DateTimeField(
                blank=True,
                db_comment="When a run last found changed words in the proposal.",
                null=True,
            ),
        ),
    ]
