from django.db import models
from django.utils import timezone


class AssistantProfile(models.Model):
    """Private, self-selected chat context. Never a claim on a public author."""

    user = models.OneToOneField("user.User", on_delete=models.CASCADE)
    openalex_author_id = models.CharField(max_length=32)
    author = models.JSONField()
    profile = models.JSONField(default=dict)
    updated_date = models.DateTimeField(auto_now=True)
    refresh_at = models.DateTimeField(default=timezone.now, db_index=True)
