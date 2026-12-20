from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from rest_framework import serializers

from ai_peer_review.constants import CATEGORY_KEYS
from ai_peer_review.models import (
    EditorialFeedback,
    EditorialFeedbackCategory,
    ExpertDimensionScore,
    KeyInsightInactiveReason,
    KeyInsightItemState,
    KeyInsightItemType,
    ProposalKeyInsight,
    ProposalKeyInsightItem,
    ProposalReview,
    RFPSummary,
    Status,
)
from ai_peer_review.services.ai_review_assessment import ai_review_is_assessed
from ai_peer_review.services.editor_flow import editor_flow_enabled
from ai_peer_review.services.key_insight_award import suggested_outcome
from ai_peer_review.services.proposal_review_scoring import category_scores
from ai_peer_review.services.report_access import KeyInsightView, key_insight_view

VIEW_CONTEXT_KEY = "key_insight_view"

_PUBLIC_STATES = (
    KeyInsightItemState.CLEAR,
    KeyInsightItemState.IN_REVIEW,
    KeyInsightItemState.CONFIRMED,
    KeyInsightItemState.NOT_CONFIRMED,
)


def _view(context) -> KeyInsightView:
    return (context or {}).get(VIEW_CONTEXT_KEY) or KeyInsightView.PUBLIC


def _check_user(user) -> dict | None:
    """Name and photo of the reviewer who gave a check."""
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


def _serialize_check(check, full: bool) -> dict:
    data = {
        "comment_id": check.comment_id,
        "user": _check_user(check.user),
        "verdict": check.verdict,
        "summary": check.summary,
    }
    if full:
        data["user_id"] = check.user_id
        data["note"] = check.note
    return data


class ProposalKeyInsightItemSerializer(serializers.ModelSerializer):
    """
    One point. Readers who are not editors, moderators or the Foundation get
    an editor's private mark as ``clear``, no question or bounty before the
    point is in review, and only the verdict, reviewer and summary of each
    answer.
    """

    checks = serializers.SerializerMethodField()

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
            "inactive_reason",
            "inactive_at",
            "reviewer_question",
            "bounty_id",
            "checks",
            "ai_note",
            "new_in_update",
            "decided_at",
            "created_date",
            "updated_date",
        ]
        read_only_fields = fields

    _FULL_ONLY_FIELDS = (
        "state_changed_by_id",
        "state_changed_at",
        "fix_suggested_at",
        # Why the AI thinks an update fixes the point, with the quote.
        "fix_note",
        "decided_by_id",
    )

    def get_checks(self, obj):
        full = _view(self.context) == KeyInsightView.FULL
        return [_serialize_check(c, full) for c in obj.checks.all()]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if _view(self.context) == KeyInsightView.FULL:
            for field in self._FULL_ONLY_FIELDS:
                value = getattr(instance, field)
                data[field] = (
                    value.isoformat() if hasattr(value, "isoformat") else value
                )
            data["suggested_outcome"] = suggested_outcome(instance.checks.all())
            return data
        if instance.state not in _PUBLIC_STATES:
            data["state"] = KeyInsightItemState.CLEAR
        if data["state"] == KeyInsightItemState.CLEAR:
            data["reviewer_question"] = None
            data["bounty_id"] = None
        return data


def _inactive_items(items, view: KeyInsightView) -> list:
    """
    Retired points for the author and editors, removed ones for editors.
    They go in their own list so that a page reading only ``items`` never
    shows them as ordinary points.
    """
    out = []
    for item in items:
        if item.state == KeyInsightItemState.REMOVED:
            if view == KeyInsightView.FULL:
                out.append(item)
        elif item.inactive_reason and view != KeyInsightView.PUBLIC:
            out.append(item)
    return out


class ProposalKeyInsightSerializer(serializers.ModelSerializer):
    items = serializers.SerializerMethodField()
    inactive_items = serializers.SerializerMethodField()

    class Meta:
        model = ProposalKeyInsight
        fields = [
            "id",
            "status",
            "tldr",
            "summary_first",
            "summary_second",
            "facts",
            "last_run_at",
            "rechecked_at",
            "recheck_status",
            "error_message",
            "llm_model",
            "processing_time",
            "created_date",
            "updated_date",
            "items",
            "inactive_items",
        ]
        read_only_fields = fields

    def _serialize_items(self, items):
        return ProposalKeyInsightItemSerializer(
            items, many=True, context=self.context
        ).data

    def get_items(self, obj):
        """Active points, for everyone."""
        return self._serialize_items([i for i in obj.items.all() if i.is_active])

    def get_inactive_items(self, obj):
        return self._serialize_items(
            _inactive_items(obj.items.all(), _view(self.context))
        )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if _view(self.context) != KeyInsightView.PUBLIC:
            data["weakness_counts"] = _weakness_counts(instance.items.all())
            if _view(self.context) != KeyInsightView.FULL:
                data["weakness_counts"].pop("fix_suggested")
            data["updates"] = _updates(instance)
        full = _view(self.context) == KeyInsightView.FULL
        data["facts"] = _visible_facts(instance.facts, full)
        return data


def _weakness_counts(items) -> dict[str, int]:
    """For the author's line: "2 resolved, 3 still open"."""
    weaknesses = [i for i in items if i.item_type == KeyInsightItemType.WEAKNESS]
    return {
        "resolved": sum(
            1
            for i in weaknesses
            if i.inactive_reason == KeyInsightInactiveReason.RESOLVED
        ),
        "open": sum(1 for i in weaknesses if i.is_active),
        # Editors: suggestions waiting for accept or dismiss.
        "fix_suggested": sum(
            1 for i in weaknesses if i.is_active and i.fix_suggested_at is not None
        ),
    }


UPDATES_MAX = 20


def _updates(key_insight) -> list[dict]:
    """
    One line per proposal update, newest first: "2 resolved, 1 new, 3 open"
    for the weaknesses.
    """
    runs = key_insight.runs.filter(is_update=True).defer("proposal_text")
    return [
        {
            "at": run.created_date.isoformat(),
            "resolved": run.resolved_count,
            "new": run.new_count,
            "open": run.open_count,
        }
        for run in runs[:UPDATES_MAX]
    ]


def _visible_facts(facts, full: bool) -> list[dict]:
    """
    Facts with a value. A fact a person edited also has ``edited_at``, and
    for editors ``edited_by_id``.
    """
    out = []
    for fact in facts or []:
        if not isinstance(fact, dict) or not fact.get("value"):
            continue
        row = {"label": fact.get("label"), "value": fact["value"]}
        if fact.get("edited_at"):
            row["edited_at"] = fact["edited_at"]
            if full:
                row["edited_by_id"] = fact.get("edited_by_id")
        out.append(row)
    return out


class ProposalReviewCreateSerializer(serializers.Serializer):
    unified_document_id = serializers.IntegerField()
    grant_id = serializers.IntegerField(required=False, allow_null=True)
    force = serializers.BooleanField(required=False, default=False)


class ProposalReviewSerializer(serializers.ModelSerializer):
    """
    The AI review with its key insights.

    Pass the request in the context to get the request user's view; without
    it the payload is the public view.
    """

    editorial_feedback = serializers.SerializerMethodField()
    key_insight = serializers.SerializerMethodField()
    category_scores = serializers.SerializerMethodField()
    editor_flow_enabled = serializers.SerializerMethodField()
    is_assessed = serializers.SerializerMethodField()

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
            "category_scores",
            "editor_flow_enabled",
            "is_assessed",
        ]
        read_only_fields = fields

    def get_editor_flow_enabled(self, obj) -> bool:
        return editor_flow_enabled(obj)

    def get_is_assessed(self, obj) -> bool | None:
        """Whether the AI review's score counts in ranking (``Review.is_assessed``)."""
        return ai_review_is_assessed(obj)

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
        request = self.context.get("request")
        view = key_insight_view(getattr(request, "user", None), obj)
        context = {**self.context, VIEW_CONTEXT_KEY: view}
        return ProposalKeyInsightSerializer(ki, context=context).data

    def get_category_scores(self, obj):
        """Slim 1-5 score per category, for the bars."""
        if obj.status != Status.COMPLETED or not obj.result_data:
            return None
        return category_scores(obj.result_data)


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
