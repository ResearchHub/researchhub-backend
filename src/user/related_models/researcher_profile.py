from django.db import models


class ResearcherProfile(models.Model):
    """Private account selection, independent of imported and verified authorship."""

    user = models.OneToOneField(
        "user.User", on_delete=models.CASCADE, related_name="researcher_profile"
    )
    openalex_author_id = models.CharField(max_length=32)
    author = models.JSONField()
    updated_date = models.DateTimeField(auto_now=True)

    @classmethod
    def selected_author_id(cls, user_id):
        """The account's explicit choice, without falling back to inferred matches."""
        return (
            cls.objects.filter(user_id=user_id)
            .values_list("openalex_author_id", flat=True)
            .first()
        )
