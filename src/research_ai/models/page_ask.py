"""Suggested questions with cached answers for proposal pages ("Ask about this
proposal").

A chip set is one generation of questions and answers for one post. Sets are
never edited: a change to the page makes a new set, and the post's state
points at the one to serve. Old sets are kept a while so feedback and chats
started from them still resolve.
"""

from django.conf import settings
from django.db import models

from utils.models import DefaultModel


class PageAskState(DefaultModel):
    """Per-post state: which chip set is served, the editor hide flag, and the
    bookkeeping that decides when a new set is generated."""

    class HiddenReason(models.TextChoices):
        EDITOR = "editor", "Hidden by an editor"
        AUTHOR_OPT_OUT = "author_opt_out", "Author opted out"

    post = models.OneToOneField(
        "researchhub_document.ResearchhubPost",
        on_delete=models.CASCADE,
        related_name="page_ask_state",
    )
    current_set = models.ForeignKey(
        "research_ai.PageAskChipSet",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        db_comment="The chip set served to readers; null until one is generated.",
    )
    is_hidden = models.BooleanField(
        default=False,
        db_comment="Hidden for everyone: the read says unavailable.",
    )
    hidden_reason = models.CharField(
        max_length=32, choices=HiddenReason.choices, blank=True, default=""
    )
    hidden_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    hidden_date = models.DateTimeField(null=True, blank=True)
    dirty_at = models.DateTimeField(
        null=True,
        blank=True,
        db_comment="When an input last changed and a new set may be due.",
    )
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    failed_attempts = models.PositiveIntegerField(
        default=0, db_comment="Failed generations since the last good one."
    )
    last_error = models.TextField(blank=True, default="")
    regen_seq = models.PositiveIntegerField(
        default=0,
        db_comment="Forced regenerations; part of the version, so a forced run "
        "makes a new set even when the page did not change.",
    )

    class Meta:
        db_table = "research_ai_page_ask_state"

    def __str__(self):
        return f"PageAskState post={self.post_id}"


class PageAskChipSet(DefaultModel):
    """One generation of chips for one post. Never edited after it is saved."""

    post = models.ForeignKey(
        "researchhub_document.ResearchhubPost",
        on_delete=models.CASCADE,
        related_name="page_ask_chip_sets",
    )
    version = models.CharField(
        max_length=12,
        db_comment="Short hash of the content hash, prompt version, model and "
        "forced-regeneration counter. Sent to clients.",
    )
    content_hash = models.CharField(
        max_length=64, db_comment="SHA-256 of the page text the model read."
    )
    prompt_version = models.CharField(max_length=32)
    llm_model = models.CharField(max_length=255)
    stats = models.JSONField(
        default=dict,
        blank=True,
        db_comment="Tokens, cost, chips and quotes dropped, duration.",
    )

    class Meta:
        db_table = "research_ai_page_ask_chip_set"
        constraints = [
            models.UniqueConstraint(
                fields=["post", "version"], name="ra_page_ask_set_post_version"
            ),
        ]
        ordering = ["-created_date"]

    def __str__(self):
        return f"PageAskChipSet post={self.post_id} version={self.version}"


class PageAskChip(DefaultModel):
    """One suggested question and its checked answer."""

    class Kind(models.TextChoices):
        GENERIC = "generic", "Generic"
        SPECIFIC = "specific", "Specific"

    chip_set = models.ForeignKey(
        PageAskChipSet, on_delete=models.CASCADE, related_name="chips"
    )
    chip_id = models.CharField(
        max_length=16, db_comment="summary, risks, reviewers, or q1 to q3."
    )
    kind = models.CharField(max_length=16, choices=Kind.choices)
    label = models.CharField(max_length=200)
    answer_markdown = models.TextField()
    sources = models.JSONField(
        default=list, blank=True, db_comment="Checked sources, contract shape."
    )
    followups = models.JSONField(default=list, blank=True)
    position = models.PositiveSmallIntegerField(default=0)
    is_hidden = models.BooleanField(default=False)

    class Meta:
        db_table = "research_ai_page_ask_chip"
        constraints = [
            models.UniqueConstraint(
                fields=["chip_set", "chip_id"], name="ra_page_ask_chip_set_chip"
            ),
        ]
        ordering = ["position"]

    def __str__(self):
        return f"PageAskChip {self.chip_id} set={self.chip_set_id}"
