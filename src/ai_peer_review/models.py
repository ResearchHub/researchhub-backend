from django.conf import settings
from django.db import models
from django.db.models import Q

from ai_peer_review.constants import CATEGORY_KEYS
from researchhub_document.related_models.researchhub_unified_document_model import (
    ResearchhubUnifiedDocument,
)
from utils.models import DefaultModel


class Status(models.TextChoices):
    """
    Lifecycle for async AI jobs: proposal review, RFP summary, proposal key insight.
    """

    PENDING = "pending", "pending"
    PROCESSING = "processing", "processing"
    COMPLETED = "completed", "completed"
    FAILED = "failed", "failed"


class OverallRating(models.TextChoices):
    """Aggregate proposal quality from recomputed category scores."""

    EXCELLENT = "excellent", "excellent"
    GOOD = "good", "good"
    ADEQUATE = "adequate", "adequate"
    MARGINAL = "marginal", "marginal"
    POOR = "poor", "poor"


class ExpertDimensionScore(models.TextChoices):
    """Human editorial assessment per dimension."""

    HIGH = "high", "high"
    MEDIUM = "medium", "medium"
    LOW = "low", "low"


class ProposalReview(DefaultModel):
    """AI structured review for a proposal (flat categories + overall fields)."""

    created_by = models.ForeignKey(
        "user.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_proposal_reviews",
    )
    unified_document = models.ForeignKey(
        ResearchhubUnifiedDocument,
        on_delete=models.CASCADE,
        related_name="proposal_reviews",
        db_comment="Proposal unified document.",
    )
    grant = models.ForeignKey(
        "purchase.Grant",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="proposal_reviews",
        db_comment="Funding opportunity context; null for standalone review.",
    )
    status = models.CharField(
        max_length=32,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    overall_rating = models.CharField(
        max_length=16,
        choices=OverallRating.choices,
        blank=True,
        null=True,
    )
    overall_rationale = models.TextField(blank=True, default="")
    overall_score_numeric = models.IntegerField(null=True, blank=True)
    result_data = models.JSONField(default=dict, blank=True)
    error_message = models.TextField(blank=True)
    progress = models.IntegerField(default=0)
    current_step = models.CharField(max_length=512, blank=True)
    llm_model = models.CharField(max_length=256, blank=True)
    processing_time = models.FloatField(null=True, blank=True)
    last_input_hash = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_comment="SHA-256 of the proposal text the last completed run read.",
    )
    proposal_edited_at = models.DateTimeField(
        null=True,
        blank=True,
        db_comment=(
            "First proposal save with new text after the last run that did not "
            "re-run because an editor had started. Cleared by the next run."
        ),
    )

    class Meta:
        db_table = "ai_peer_review_proposalreview"
        ordering = ["-created_date"]
        constraints = [
            models.UniqueConstraint(
                fields=["unified_document", "grant"],
                condition=Q(grant__isnull=False),
                name="ai_peer_review_pr_ud_grant_nn",
            ),
            models.UniqueConstraint(
                fields=["unified_document"],
                condition=Q(grant__isnull=True),
                name="ai_peer_review_pr_ud_standalone",
            ),
        ]
        indexes = [
            models.Index(
                fields=["grant", "status"],
                name="ai_peer_review_pr_grant_status",
            ),
        ]

    def __str__(self):
        return f"ProposalReview {self.id} ({self.status})"


class RFPSummary(DefaultModel):
    """
    RFP brief (~500 words) and comparison across proposals.
    """

    grant = models.OneToOneField(
        "purchase.Grant",
        on_delete=models.CASCADE,
        related_name="ai_peer_review_rfp_summary",
    )
    created_by = models.ForeignKey(
        "user.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_rfp_summaries",
    )
    status = models.CharField(
        max_length=32,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    summary_content = models.TextField(blank=True)
    executive_comparison_summary = models.TextField(
        blank=True,
        db_comment="Funder-facing comparison across proposals.",
    )
    executive_comparison_updated_date = models.DateTimeField(null=True, blank=True)
    error_message = models.TextField(blank=True)
    llm_model = models.CharField(max_length=256, blank=True)
    processing_time = models.FloatField(null=True, blank=True)

    class Meta:
        db_table = "ai_peer_review_rfp_summary"
        ordering = ["-updated_date"]

    def __str__(self):
        return f"RFPSummary grant={self.grant_id} ({self.status})"


class EditorialFeedback(DefaultModel):
    """
    One human editorial assessment per proposal.
    Any editor or moderator may create or update.
    """

    unified_document = models.OneToOneField(
        ResearchhubUnifiedDocument,
        on_delete=models.CASCADE,
        related_name="ai_peer_review_editorial_feedback",
        db_comment="At most one editorial feedback row per unified document.",
    )
    created_by = models.ForeignKey(
        "user.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ai_peer_review_editorial_feedbacks_created",
        db_comment="Editor who first created this feedback row.",
    )
    updated_by = models.ForeignKey(
        "user.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ai_peer_review_editorial_feedbacks_updated",
        db_comment="Editor who last saved changes.",
    )
    expert_insights = models.TextField(blank=True)

    class Meta:
        db_table = "ai_peer_review_editorial_feedback"

    def __str__(self):
        return f"EditorialFeedback ud={self.unified_document_id}"


class EditorialFeedbackCategory(DefaultModel):
    """Per-category human editorial score for a proposal."""

    feedback = models.ForeignKey(
        EditorialFeedback,
        on_delete=models.CASCADE,
        related_name="categories",
    )
    category_code = models.CharField(
        max_length=64,
        choices=[(k, k) for k in CATEGORY_KEYS],
    )
    score = models.CharField(max_length=16, choices=ExpertDimensionScore.choices)

    class Meta:
        db_table = "ai_peer_review_editorial_feedback_category"
        unique_together = [("feedback", "category_code")]

    def __str__(self):
        return f"EditorialFeedbackCategory {self.category_code}={self.score}"


class KeyInsightItemType(models.TextChoices):
    """Pros / cons row type for key insights."""

    STRENGTH = "strength", "strength"
    WEAKNESS = "weakness", "weakness"


class RecheckStatus(models.TextChoices):
    """How the last requested key-insights run ended."""

    PENDING = "pending", "pending"
    DONE = "done", "done"
    SKIPPED_LIMIT = "skipped_limit", "skipped_limit"
    FAILED = "failed", "failed"


class ProposalKeyInsight(DefaultModel):
    """
    Short TLDR and pros/cons.
    """

    proposal_review = models.OneToOneField(
        ProposalReview,
        on_delete=models.CASCADE,
        related_name="key_insight",
    )
    status = models.CharField(
        max_length=32,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    tldr = models.TextField(blank=True, default="")
    summary_first = models.TextField(
        blank=True,
        default="",
        db_comment="First sentence of the summary; empty for older rows.",
    )
    summary_second = models.TextField(
        blank=True,
        default="",
        db_comment="Second sentence of the summary; empty for older rows.",
    )
    facts = models.JSONField(
        default=list,
        blank=True,
        db_comment='Short facts, e.g. [{"label": "Runs", "value": "18 months"}].',
    )
    finished_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        db_comment='Editor who finished the check ("All clear" or the last award).',
    )
    finished_at = models.DateTimeField(null=True, blank=True)
    last_run_at = models.DateTimeField(
        null=True,
        blank=True,
        db_comment="When the last key-insights run completed.",
    )
    rechecked_at = models.DateTimeField(
        null=True,
        blank=True,
        db_comment="When the last requested run ended, however it ended.",
    )
    recheck_status = models.CharField(
        max_length=16,
        choices=RecheckStatus.choices,
        blank=True,
        default="",
    )
    error_message = models.TextField(blank=True)
    llm_model = models.CharField(max_length=256, blank=True)
    processing_time = models.FloatField(null=True, blank=True)

    class Meta:
        db_table = "ai_peer_review_proposal_key_insight"
        ordering = ["-created_date"]

    def __str__(self):
        return f"ProposalKeyInsight review={self.proposal_review_id} ({self.status})"


class ProposalKeyInsightRun(DefaultModel):
    """
    One completed key-insights run: the proposal text it read, and how the
    weaknesses changed ("2 resolved, 1 new, 3 open").
    """

    key_insight = models.ForeignKey(
        ProposalKeyInsight,
        on_delete=models.CASCADE,
        related_name="runs",
    )
    proposal_text = models.TextField(
        blank=True,
        default="",
        db_comment="The proposal text this run read, to see what an update changed.",
    )
    is_update = models.BooleanField(
        default=False,
        db_comment="The proposal text changed since the run before.",
    )
    resolved_count = models.PositiveSmallIntegerField(
        default=0, db_comment="Weaknesses this run resolved."
    )
    new_count = models.PositiveSmallIntegerField(
        default=0, db_comment="Weaknesses this run added."
    )
    open_count = models.PositiveSmallIntegerField(
        default=0, db_comment="Active weaknesses after this run."
    )

    class Meta:
        db_table = "ai_peer_review_proposal_key_insight_run"
        ordering = ["-created_date", "-id"]

    def __str__(self):
        return f"ProposalKeyInsightRun key_insight={self.key_insight_id}"


class KeyInsightItemState(models.TextChoices):
    """
    Editor and review state of a key insight.

    ``clear`` items are trusted as written. Editors mark items
    ``needs_review`` (or ``removed``); a review bounty moves them to
    ``in_review``; the award decides ``confirmed`` or ``not_confirmed``.
    """

    CLEAR = "clear", "clear"
    NEEDS_REVIEW = "needs_review", "needs_review"
    IN_REVIEW = "in_review", "in_review"
    CONFIRMED = "confirmed", "confirmed"
    NOT_CONFIRMED = "not_confirmed", "not_confirmed"
    REMOVED = "removed", "removed"


class KeyInsightInactiveReason(models.TextChoices):
    """Why a point left the active list. Empty for an active point."""

    RESOLVED = "resolved", "resolved"
    OUTDATED = "outdated", "outdated"


class KeyInsightVerdict(models.TextChoices):
    """A reviewer's answer on a point: Valid / Partly valid / Not valid."""

    AGREE = "agree", "agree"
    PARTLY = "partly", "partly"
    DISAGREE = "disagree", "disagree"


class ProposalKeyInsightItem(DefaultModel):
    """
    Single strength or weakness line under a ProposalKeyInsight.

    Points are stable: runs update, add or make them inactive, never delete.
    """

    key_insight = models.ForeignKey(
        ProposalKeyInsight,
        on_delete=models.CASCADE,
        related_name="items",
    )
    item_type = models.CharField(
        max_length=16,
        choices=KeyInsightItemType.choices,
    )
    label = models.CharField(max_length=200)
    description = models.TextField(blank=True, default="")
    order = models.PositiveSmallIntegerField(default=0)
    section = models.CharField(
        max_length=128,
        null=True,
        blank=True,
        db_comment="Proposal heading the point refers to.",
    )
    reviewer_question = models.TextField(
        null=True,
        blank=True,
        db_comment="What reviewers are asked about this point.",
    )
    state = models.CharField(
        max_length=16,
        choices=KeyInsightItemState.choices,
        default=KeyInsightItemState.CLEAR,
        db_index=True,
    )
    state_changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        db_comment="Who last marked, cleared, removed or restored the point.",
    )
    state_changed_at = models.DateTimeField(null=True, blank=True)
    inactive_reason = models.CharField(
        max_length=16,
        choices=KeyInsightInactiveReason.choices,
        blank=True,
        default="",
        db_index=True,
    )
    inactive_at = models.DateTimeField(null=True, blank=True)
    fix_suggested_at = models.DateTimeField(
        null=True,
        blank=True,
        db_comment=(
            "The AI thinks an update fixes this point after a person checked "
            "it; the editor decides."
        ),
    )
    fix_note = models.TextField(
        blank=True,
        default="",
        db_comment=(
            "Why the AI thinks an update fixes this point, with the quote from "
            "the proposal."
        ),
    )
    bounty = models.ForeignKey(
        "reputation.Bounty",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="key_insight_items",
    )
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    ai_note = models.TextField(
        blank=True,
        default="",
        db_comment="The AI's note after an award; a decided point's text stays.",
    )
    new_in_update = models.BooleanField(
        default=False,
        db_comment=(
            "Added by a run after a proposal update, because the update "
            "introduced it or it is urgent."
        ),
    )

    class Meta:
        db_table = "ai_peer_review_proposal_key_insight_item"
        ordering = ["item_type", "order", "id"]

    def __str__(self):
        return f"ProposalKeyInsightItem {self.item_type} {self.label!r}"

    @property
    def is_active(self) -> bool:
        return not self.inactive_reason and self.state != KeyInsightItemState.REMOVED


class KeyInsightCheck(DefaultModel):
    """A reviewer's verdict on one key insight, given with their review."""

    item = models.ForeignKey(
        ProposalKeyInsightItem,
        on_delete=models.CASCADE,
        related_name="checks",
    )
    comment = models.ForeignKey(
        "researchhub_comment.RhCommentModel",
        on_delete=models.CASCADE,
        related_name="key_insight_checks",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="key_insight_checks",
    )
    verdict = models.CharField(max_length=16, choices=KeyInsightVerdict.choices)
    note = models.TextField(
        blank=True,
        default="",
        db_comment="The reviewer's full answer on the point.",
    )
    summary = models.TextField(
        null=True,
        blank=True,
        db_comment="1-2 AI sentences on the answer, written after the award.",
    )

    class Meta:
        db_table = "ai_peer_review_key_insight_check"
        ordering = ["created_date", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["item", "comment"],
                name="ai_peer_review_key_insight_check_item_comment_uniq",
            )
        ]

    def __str__(self):
        return f"KeyInsightCheck item={self.item_id} {self.verdict}"
