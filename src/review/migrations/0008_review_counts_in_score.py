from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("review", "0007_delete_peerreview"),
    ]

    operations = [
        migrations.AddField(
            model_name="review",
            name="counts_in_score",
            field=models.BooleanField(db_default=True, default=True),
        ),
    ]
