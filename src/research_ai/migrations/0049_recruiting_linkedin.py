from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("research_ai", "0048_recruiting_refill_job"),
    ]

    operations = [
        migrations.AddField(
            model_name="recruitinglistentry",
            name="linkedin_url",
            field=models.URLField(
                blank=True,
                db_comment="A linkedin.com/in profile from the last email lookup, which never reads LinkedIn itself.",
                db_default="",
                default="",
                max_length=255,
            ),
        ),
        migrations.AddField(
            model_name="recruitinglistentry",
            name="linkedin_source_url",
            field=models.URLField(
                blank=True,
                db_comment="The page that linked to linkedin_url; blank when it came from a web search result naming the person.",
                db_default="",
                default="",
                max_length=2048,
            ),
        ),
    ]
