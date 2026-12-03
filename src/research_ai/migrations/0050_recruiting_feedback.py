import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("research_ai", "0049_recruiting_linkedin"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="RecruitingFeedback",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("created_date", models.DateTimeField(auto_now_add=True)),
                ("updated_date", models.DateTimeField(auto_now=True)),
                (
                    "openalex_id",
                    models.CharField(
                        blank=True,
                        db_comment="The listed person it is about; blank for a note.",
                        default="",
                        max_length=32,
                    ),
                ),
                (
                    "verdict",
                    models.CharField(
                        blank=True,
                        choices=[("good_fit", "Good fit"), ("not_a_fit", "Not a fit")],
                        db_comment="Whether the person fits; blank when not said, or for a note.",
                        default="",
                        max_length=16,
                    ),
                ),
                ("comment", models.TextField(blank=True, default="")),
                (
                    "context",
                    models.JSONField(
                        blank=True,
                        db_comment="What the recruiter was looking at when it was saved: the person as listed (name, institution, rank, reason) or the list's size and filters.",
                        default=dict,
                    ),
                ),
                (
                    "conversation",
                    models.ForeignKey(
                        blank=True,
                        db_comment="The search it is about; null when about the tool as a whole.",
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="recruiting_feedback",
                        to="research_ai.agentconversation",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="recruiting_feedback",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "db_table": "research_ai_recruiting_feedback",
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("openalex_id", ""), _negated=True),
                        fields=("conversation", "openalex_id"),
                        name="ra_recruiting_feedback_person",
                    )
                ],
            },
        ),
    ]
