from django.db import models

from research_ai.models.agent import AgentConversation
from utils.models import DefaultModel, SoftDeletableModel


class RecruitingCandidate(DefaultModel):
    """A researcher ``find_people`` returned in one recruiting chat.

    The agent may put on the chat's list only people recorded here (or already
    on it), and the list's name, institution, metrics and papers are copied
    from ``record``, never from the model. A later search that returns the
    same person replaces the record.
    """

    conversation = models.ForeignKey(
        AgentConversation,
        on_delete=models.CASCADE,
        related_name="recruiting_candidates",
        db_index=False,
    )
    openalex_id = models.CharField(
        max_length=32, db_comment="Bare upper-case OpenAlex author id, e.g. A123."
    )
    record = models.JSONField(
        db_comment=(
            "The person as find_people built it from OpenAlex, with every matched work."
        )
    )

    class Meta:
        db_table = "research_ai_recruiting_candidate"
        constraints = [
            models.UniqueConstraint(
                fields=["conversation", "openalex_id"],
                name="ra_recruiting_candidate_unique",
            )
        ]


class RecruitingList(DefaultModel):
    """The one ranked list of researchers a recruiting chat builds."""

    conversation = models.OneToOneField(
        AgentConversation,
        on_delete=models.CASCADE,
        related_name="recruiting_list",
    )
    version = models.PositiveIntegerField(
        default=0,
        db_comment="Bumped on every change, so a client can tell it must refetch.",
    )

    class Meta:
        db_table = "research_ai_recruiting_list"


class RecruitingListEntry(DefaultModel, SoftDeletableModel):
    """One person on a recruiting list.

    Everything but ``rank`` and ``reason`` is copied from the person's
    ``RecruitingCandidate`` record when the agent adds them. A person the
    agent drops is deleted; one the user removes is soft-deleted instead, so
    the row keeps them off the list for good.
    """

    recruiting_list = models.ForeignKey(
        RecruitingList,
        on_delete=models.CASCADE,
        related_name="entries",
        db_index=False,
    )
    openalex_id = models.CharField(max_length=32)
    rank = models.PositiveIntegerField(
        null=True, blank=True, db_comment="1-based; null once the user removed them."
    )
    reason = models.TextField(
        blank=True, db_comment="The agent's one line on why they fit."
    )
    name = models.CharField(max_length=255)
    institution = models.CharField(max_length=255, blank=True)
    country = models.CharField(max_length=8, blank=True)
    orcid = models.CharField(max_length=32, blank=True)
    h_index = models.PositiveIntegerField(null=True, blank=True)
    works_count = models.PositiveIntegerField(null=True, blank=True)
    cited_by_count = models.PositiveBigIntegerField(null=True, blank=True)
    works = models.JSONField(
        default=list,
        db_comment="Every matched work, strongest first; the first three are shown.",
    )

    class Meta:
        db_table = "research_ai_recruiting_list_entry"
        constraints = [
            models.UniqueConstraint(
                fields=["recruiting_list", "openalex_id"],
                name="ra_recruiting_entry_unique",
            )
        ]


class RecruiterProfile(DefaultModel):
    """The recruiter mark: the account completed recruiting onboarding.

    One per user, created by the onboarding screen and needed (with being
    allowed to onboard) to use ResearchHub Recruiting. It has no other
    effect on the account.
    """

    user = models.OneToOneField(
        "user.User",
        on_delete=models.CASCADE,
        related_name="recruiter_profile",
    )
    company = models.CharField(max_length=200)
    hiring_focus = models.CharField(
        max_length=500, db_comment="What the recruiter hires for, in their words."
    )
    terms_version = models.CharField(
        max_length=32,
        db_comment="Label of the terms text accepted at onboarding, e.g. tos-2026-11.",
    )
    terms_accepted_at = models.DateTimeField()

    class Meta:
        db_table = "research_ai_recruiter_profile"
