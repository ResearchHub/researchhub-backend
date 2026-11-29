from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from rest_framework import serializers

from ai_peer_review.constants import CATEGORY_KEYS
from ai_peer_review.models import (
    EditorialFeedback,
    EditorialFeedbackCategory,
    ExpertDimensionScore,
    KeyInsightCheck,
    KeyInsightItemState,
    ProposalKeyInsight,
    ProposalKeyInsightItem,
    ProposalReview,
    RFPSummary,
    Status,
)
from ai_peer_review.services.key_insight_review_service import suggested_outcome
from ai_peer_review.services.proposal_review_scoring import category_scores
from ai_peer_review.services.report_access import is_editor_or_moderator


class KeyInsightCheckSerializer(serializers.ModelSerializer):
    class Meta:
        model = KeyInsightCheck
        fields = [
            "id",
            "item_id",
            "comment_id",
            "user_id",
            "verdict",
            "note",
            "summary",
        ]
        read_only_fields = fields


def _check_user(user) -> dict | None:
    """Name and photo of the reviewer who gave a check, for quoted notes."""
    if user is None:
        return None
    author = getattr(user, "author_profile", None)
    photo = None
    try:
        if author is not None and author.profile_image and author.profile_image.name:
            photo = author.profile_image.url
    except Exception:
        photo = None
    first = (getattr(author, "first_name", None) or user.first_name or "").strip()
    last = (getattr(author, "last_name", None) or user.last_name or "").strip()
    return {
        "id": user.id,
        "author_id": getattr(author, "id", None),
        "name": f"{first} {last}".strip(),
        "profile_image": photo,
    }


class ProposalKeyInsightItemSerializer(serializers.ModelSerializer):
    checks = serializers.SerializerMethodField()
    suggested_outcome = serializers.SerializerMethodField()

    class Meta:
        model = ProposalKeyInsightItem
        fields = [
            "id",
            "item_type",
            "label",
            "description",
            "section",
            "order",
            "state",
            "source",
            "source_comment_id",
            "reviewer_question",
            "bounty_id",
            "checks",
            "suggested_outcome",
            "decided_by_id",
            "decided_at",
            "created_date",
            "updated_date",
        ]
        read_only_fields = fields

    def get_checks(self, obj):
        return [
            {
                "comment_id": c.comment_id,
                "user_id": c.user_id,
                "user": _check_user(c.user),
                "verdict": c.verdict,
                "note": c.note,
                "summary": c.summary,
            }
            for c in obj.checks.all()
        ]

    def get_suggested_outcome(self, obj):
        return suggested_outcome(obj.checks.all())


def _can_see_removed_key_insights(context) -> bool:
    """Removed items are shown to editors and moderators only."""
    if "show_removed_key_insights" in context:
        return bool(context["show_removed_key_insights"])
    request = context.get("request")
    user = getattr(request, "user", None)
    return bool(user is not None and is_editor_or_moderator(user))


class ProposalKeyInsightSerializer(serializers.ModelSerializer):
    items = serializers.SerializerMethodField()

    class Meta:
        model = ProposalKeyInsight
        fields = [
            "id",
            "status",
            "tldr",
            "facts",
            "error_message",
            "llm_model",
            "processing_time",
            "created_date",
            "updated_date",
            "items",
        ]
        read_only_fields = fields

    def get_items(self, obj):
        items = list(obj.items.all())
        if not _can_see_removed_key_insights(self.context):
            items = [i for i in items if i.state != KeyInsightItemState.REMOVED]
        return ProposalKeyInsightItemSerializer(
            items, many=True, context=self.context
        ).data


class ProposalReviewCreateSerializer(serializers.Serializer):
    unified_document_id = serializers.IntegerField()
    grant_id = serializers.IntegerField(required=False, allow_null=True)
    # Re-run a completed review (editor's "Re-run" after the proposal changed).
    force = serializers.BooleanField(required=False, default=False)


class ProposalReviewSerializer(serializers.ModelSerializer):
    editorial_feedback = serializers.SerializerMethodField()
    key_insight = serializers.SerializerMethodField()
    # Set when the proposal was saved with new text after the last run and the
    # AI did not re-run because an editor had started; null otherwise.
    proposal_edited_since = serializers.DateTimeField(
        source="proposal_edited_at", read_only=True
    )

    class Meta:
        model = ProposalReview
        fields = [
            "id",
            "unified_document_id",
            "grant_id",
            "created_by_id",
            "status",
            "overall_rating",
            "overall_rationale",
            "overall_score_numeric",
            "result_data",
            "error_message",
            "progress",
            "current_step",
            "llm_model",
            "processing_time",
            "created_date",
            "updated_date",
            "editorial_feedback",
            "key_insight",
            "proposal_edited_since",
        ]
        read_only_fields = fields

    def get_editorial_feedback(self, obj):
        try:
            fb = obj.unified_document.ai_peer_review_editorial_feedback
        except ObjectDoesNotExist:
            return None
        return EditorialFeedbackSerializer(fb).data

    def get_key_insight(self, obj):
        try:
            ki = obj.key_insight
        except ObjectDoesNotExist:
            return None
        context = dict(self.context)
        if "show_removed_key_insights" not in context:
            context["show_removed_key_insights"] = _can_see_removed_key_insights(
                context
            )
        return ProposalKeyInsightSerializer(ki, context=context).data


class RFPSummarySerializer(serializers.ModelSerializer):
    class Meta:
        model = RFPSummary
        fields = [
            "id",
            "grant_id",
            "status",
            "summary_content",
            "executive_comparison_summary",
            "executive_comparison_updated_date",
            "error_message",
            "llm_model",
            "processing_time",
            "created_date",
            "updated_date",
        ]
        read_only_fields = fields


class RfpBriefRefreshSerializer(serializers.Serializer):
    """POST body for `POST /api/ai_peer_review/rfp/<grant_id>/`."""

    force = serializers.BooleanField(required=False, default=False)


class EditorialFeedbackCategoryEntrySerializer(serializers.Serializer):
    category_code = serializers.ChoiceField(choices=[(k, k) for k in CATEGORY_KEYS])
    score = serializers.ChoiceField(choices=ExpertDimensionScore.choices)


class EditorialFeedbackSerializer(serializers.ModelSerializer):
    categories = serializers.SerializerMethodField()

    class Meta:
        model = EditorialFeedback
        fields = [
            "id",
            "unified_document_id",
            "created_by_id",
            "updated_by_id",
            "categories",
            "expert_insights",
            "created_date",
            "updated_date",
        ]
        read_only_fields = [
            "id",
            "unified_document_id",
            "created_by_id",
            "updated_by_id",
            "created_date",
            "updated_date",
        ]

    def get_categories(self, obj):
        rows = sorted(
            obj.categories.all(),
            key=lambda r: (
                CATEGORY_KEYS.index(r.category_code)
                if r.category_code in CATEGORY_KEYS
                else 99
            ),
        )
        return [{"category_code": r.category_code, "score": r.score} for r in rows]


class EditorialFeedbackUpsertSerializer(serializers.Serializer):
    """
    Create: all category codes required (partial=False on the view).
    Update: optional fields; when ``categories`` is sent, child rows are replaced.
    """

    expert_insights = serializers.CharField(required=False, allow_blank=True)
    categories = serializers.ListField(
        child=EditorialFeedbackCategoryEntrySerializer(),
        required=False,
    )

    def validate_categories(self, value):
        codes = {entry["category_code"] for entry in value}
        if len(codes) != len(value):
            raise serializers.ValidationError("Duplicate category_code entries.")
        return value

    def validate(self, attrs):
        is_create = self.context.get("is_create", False)
        cats = attrs.get("categories")
        if is_create:
            if not cats:
                raise serializers.ValidationError(
                    {"categories": "This field is required when creating feedback."}
                )
            provided = {c["category_code"] for c in cats}
            required = set(CATEGORY_KEYS)
            if provided != required:
                raise serializers.ValidationError(
                    {
                        "categories": (
                            "Must include exactly one score per category. "
                            f"Missing: {sorted(required - provided)} "
                            f"Unexpected: {sorted(provided - required)}"
                        )
                    }
                )
        return attrs


def replace_editorial_feedback_categories(
    feedback: EditorialFeedback,
    categories: list[dict],
) -> None:
    with transaction.atomic():
        feedback.categories.all().delete()
        EditorialFeedbackCategory.objects.bulk_create(
            [
                EditorialFeedbackCategory(
                    feedback=feedback,
                    category_code=row["category_code"],
                    score=row["score"],
                )
                for row in categories
            ]
        )


def serialize_ai_peer_review_summary(review: ProposalReview | None) -> dict | None:
    """Compact AI peer review payload for feeds."""
    if review is None:
        return None
    return {
        "id": review.id,
        "status": review.status,
        "overall_rating": review.overall_rating,
        "overall_score_numeric": review.overall_score_numeric,
        "grant_id": review.grant_id,
        "updated_date": (
            review.updated_date.isoformat() if review.updated_date else None
        ),
    }


def build_proposal_comparison_row(
    review: ProposalReview | None,
    ud_id: int,
    title: str,
    editorial_feedback: dict | None = None,
):
    row = {
        "unified_document_id": ud_id,
        "proposal_title": title,
        "review_id": None,
        "status": None,
        "overall_rating": None,
        "overall_score_numeric": None,
        "categories": None,
        "editorial_feedback": editorial_feedback,
    }
    if review is None:
        return row
    row["review_id"] = review.id
    row["status"] = review.status
    row["overall_rating"] = review.overall_rating
    row["overall_score_numeric"] = review.overall_score_numeric
    if review.status == Status.COMPLETED and review.result_data:
        cats = category_scores(review.result_data)
        row["categories"] = {k: cats.get(k) for k in CATEGORY_KEYS}
    return row
