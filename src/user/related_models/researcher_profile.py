from django.contrib.postgres.fields import ArrayField
from django.db import models


class ResearcherProfile(models.Model):
    """Private account selection, independent of imported and verified authorship.

    OpenAlex can split one person across several author records, so an account
    selects a list of them. The first is the primary record.
    """

    user = models.OneToOneField(
        "user.User", on_delete=models.CASCADE, related_name="researcher_profile"
    )
    openalex_author_ids = ArrayField(models.CharField(max_length=32))
    # One OpenAlex author view per ID, in the same order.
    authors = models.JSONField()
    updated_date = models.DateTimeField(auto_now=True)

    @classmethod
    def selected_author_ids(cls, user_id) -> list[str]:
        """The account's explicit choice, without falling back to inferred matches."""
        return list(
            cls.objects.filter(user_id=user_id)
            .values_list("openalex_author_ids", flat=True)
            .first()
            or []
        )
