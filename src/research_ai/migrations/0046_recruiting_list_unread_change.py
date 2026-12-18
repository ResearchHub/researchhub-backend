from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("research_ai", "0045_recruiting_pass_subscription"),
    ]

    operations = [
        migrations.AddField(
            model_name="recruitinglist",
            name="unread_change_version",
            field=models.PositiveIntegerField(
                blank=True,
                db_comment="Version of the latest change made outside an agent turn (the recruiter's filters); null once the agent revised the list from a read of that version or later.",
                null=True,
            ),
        ),
    ]
