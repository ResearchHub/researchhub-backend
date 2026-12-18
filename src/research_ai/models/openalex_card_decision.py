from django.db import models


class OpenAlexCardDecision(models.Model):
    """One historical confirmation per card, independent of later account edits."""

    class Intent(models.TextChoices):
        LINK = "link"
        REMOVE = "remove"

    execution = models.ForeignKey(
        "research_ai.AgentExecution", on_delete=models.CASCADE
    )
    intent = models.CharField(max_length=6, choices=Intent)
    # Only IDs from the displayed card. Never copy the entire account selection.
    outcomes = models.JSONField()
    created_date = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["execution", "intent"], name="unique_openalex_card_decision"
            ),
        ]
