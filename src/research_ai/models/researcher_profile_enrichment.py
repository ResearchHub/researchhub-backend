from django.db import models
from django.utils import timezone


class ResearcherProfileEnrichment(models.Model):
    """Generated works and capabilities, invalidated when the selection changes."""

    researcher_profile = models.OneToOneField(
        "user.ResearcherProfile",
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="ai_enrichment",
    )
    profile = models.JSONField(default=dict)
    refresh_at = models.DateTimeField(default=timezone.now, db_index=True)
