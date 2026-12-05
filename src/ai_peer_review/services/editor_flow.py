"""
The editor flow on key insights: editors mark points, finish the check
("All clear"), and edit facts. Everything here is behind the
``AI_REVIEW_EDITOR_FLOW`` setting: ``off``, ``on``, or a comma-separated
list of grant (RFP) ids to pilot on.
"""

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from ai_peer_review.models import (
    KeyInsightInactiveReason,
    KeyInsightItemState,
    ProposalKeyInsight,
    ProposalKeyInsightItem,
    ProposalReview,
    Status,
)
from ai_peer_review.services.key_insight_points import FACT_LABELS, FACT_VALUE_MAX
from ai_peer_review.services.report_access import (
    KeyInsightView,
    is_editor_or_moderator,
    key_insight_view,
)
from reputation.models import Bounty

EDITOR_STATES = (
    KeyInsightItemState.CLEAR,
    KeyInsightItemState.NEEDS_REVIEW,
    KeyInsightItemState.REMOVED,
)
# A bounty or the award decides these; an editor cannot change them here.
FIX_ACCEPT = "accept"
FIX_DISMISS = "dismiss"
FIX_ACTIONS = (FIX_ACCEPT, FIX_DISMISS)

LOCKED_STATES = (
    KeyInsightItemState.IN_REVIEW,
    KeyInsightItemState.CONFIRMED,
    KeyInsightItemState.NOT_CONFIRMED,
)
QUESTION_MAX = 1000


def _setting() -> str:
    return str(getattr(settings, "AI_REVIEW_EDITOR_FLOW", "off") or "off").strip()


def editor_flow_enabled(review: ProposalReview) -> bool:
    value = _setting().lower()
    if value == "on":
        return True
    if value in ("", "off"):
        return False
    grant_ids = {part.strip() for part in value.split(",")}
    return review.grant_id is not None and str(review.grant_id) in grant_ids


def editor_flow_off() -> bool:
    """The setting is off everywhere: callers can skip their queries."""
    return _setting().lower() in ("", "off")


def review_notices_wait_for_award(unified_document_id: int | None) -> bool:
    """
    With the setting on for this proposal, the "new review" notices to its
    creator and to the RFP owner go out when the review is awarded or
    tipped, not when it is posted.
    """
    if not unified_document_id or editor_flow_off():
        return False
    return any(
        editor_flow_enabled(review)
        for review in ProposalReview.objects.filter(
            unified_document_id=unified_document_id
        ).only("id", "grant_id")
    )


def editor_has_started(review: ProposalReview) -> bool:
    """
    An editor acted on this proposal: a point is no longer ``clear``, the
    check was finished ("All clear"), or a review bounty is open or being
    assessed. From then on proposal saves do not re-run the AI on their own.
    """
    if ProposalKeyInsight.objects.filter(
        proposal_review=review, finished_at__isnull=False
    ).exists():
        return True
    if (
        ProposalKeyInsightItem.objects.filter(key_insight__proposal_review=review)
        .exclude(state=KeyInsightItemState.CLEAR)
        .exists()
    ):
        return True
    return Bounty.objects.filter(
        unified_document_id=review.unified_document_id,
        bounty_type=Bounty.Type.REVIEW,
        status__in=(Bounty.OPEN, Bounty.ASSESSMENT),
    ).exists()


def require_flow(review: ProposalReview) -> None:
    if not editor_flow_enabled(review):
        raise PermissionDenied("The editor flow is off for this proposal.")


def _require_editor(user) -> None:
    if not is_editor_or_moderator(user):
        raise PermissionDenied("Only editors and moderators can do this.")


def _completed_key_insight(review: ProposalReview) -> ProposalKeyInsight:
    try:
        key_insight = (
            ProposalKeyInsight.objects.select_for_update()
            .filter(proposal_review=review)
            .get()
        )
    except ProposalKeyInsight.DoesNotExist:
        raise ValidationError({"detail": "Key insights are not ready yet."}) from None
    if key_insight.status != Status.COMPLETED:
        raise ValidationError({"detail": "Key insights are not ready yet."})
    return key_insight


def _clean_question(value) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError({"reviewer_question": "Must be text or null."})
    value = value.strip()
    if len(value) > QUESTION_MAX:
        raise ValidationError(
            {"reviewer_question": f"At most {QUESTION_MAX} characters."}
        )
    return value or None


class EditorFlowService:
    def update_item(self, item_id: int, user, data: dict) -> ProposalKeyInsightItem:
        """
        An editor's change to one point: ``state`` (clear, needs_review,
        removed) and/or ``reviewer_question``. Setting ``clear`` or
        ``needs_review`` on a removed or retired point restores it.
        ``fix`` (accept or dismiss) answers the AI's suggestion that an update
        fixes the point, on its own in the body.
        """
        if "fix" in data:
            return self._answer_fix(item_id, user, data)
        if "state" not in data and "reviewer_question" not in data:
            raise ValidationError({"detail": "Send state and/or reviewer_question."})
        _require_editor(user)
        with transaction.atomic():
            try:
                item = (
                    ProposalKeyInsightItem.objects.select_for_update()
                    .select_related("key_insight__proposal_review")
                    .get(pk=item_id)
                )
            except ProposalKeyInsightItem.DoesNotExist:
                raise NotFound("Key insight point not found.") from None
            require_flow(item.key_insight.proposal_review)
            if item.state in LOCKED_STATES:
                raise ValidationError(
                    {"detail": f"The point is {item.state} and cannot be changed."}
                )
            if item.key_insight.finished_at is not None:
                raise ValidationError(
                    {"detail": "The check is finished. Reopen it first."}
                )

            now = timezone.now()
            fields = ["updated_date"]
            if "state" in data:
                state = data["state"]
                if state not in EDITOR_STATES:
                    raise ValidationError(
                        {"state": "Must be one of: " + ", ".join(EDITOR_STATES)}
                    )
                if state != KeyInsightItemState.REMOVED and item.inactive_reason:
                    item.inactive_reason = ""
                    item.inactive_at = None
                    item.fix_note = ""
                    fields += ["inactive_reason", "inactive_at", "fix_note"]
                if state != item.state:
                    item.state = state
                    item.state_changed_by = user
                    item.state_changed_at = now
                    fields += ["state", "state_changed_by", "state_changed_at"]
            if "reviewer_question" in data:
                item.reviewer_question = _clean_question(data["reviewer_question"])
                fields.append("reviewer_question")
            item.save(update_fields=fields)
        return item

    def _answer_fix(self, item_id: int, user, data: dict) -> ProposalKeyInsightItem:
        """
        The editor's answer to the AI's suggestion that an update fixes the
        point (``fix_note``). The AI never retires a point here by itself.

        - ``accept``: the point is resolved and becomes inactive. Not while
          it is in review: award or close the bounty first.
        - ``dismiss``: the point stays as it is.

        Works after "All clear" too, as the suggestion comes from an update
        made after the editor finished.
        """
        action = data.get("fix")
        if action not in FIX_ACTIONS or len(data) != 1:
            raise ValidationError({"fix": "Send only fix: accept or dismiss."})
        _require_editor(user)
        with transaction.atomic():
            try:
                item = (
                    ProposalKeyInsightItem.objects.select_for_update()
                    .select_related("key_insight__proposal_review")
                    .get(pk=item_id)
                )
            except ProposalKeyInsightItem.DoesNotExist:
                raise NotFound("Key insight point not found.") from None
            require_flow(item.key_insight.proposal_review)
            if item.fix_suggested_at is None or not item.is_active:
                raise ValidationError({"fix": "No AI fix to answer on this point."})
            if action == FIX_ACCEPT and item.state == KeyInsightItemState.IN_REVIEW:
                raise ValidationError(
                    {"fix": "The point is in review. Award or close the bounty first."}
                )
            now = timezone.now()
            fields = ["fix_suggested_at", "updated_date"]
            item.fix_suggested_at = None
            if action == FIX_ACCEPT:
                item.inactive_reason = KeyInsightInactiveReason.RESOLVED
                item.inactive_at = now
                item.state_changed_by = user
                item.state_changed_at = now
                fields += [
                    "inactive_reason",
                    "inactive_at",
                    "state_changed_by",
                    "state_changed_at",
                ]
            else:
                item.fix_note = ""
                fields.append("fix_note")
            item.save(update_fields=fields)
        return item

    def finish(self, review: ProposalReview, user) -> ProposalKeyInsight:
        """
        "All clear": marked points go back to ``clear`` and the check is
        finished. Refused while a point is in review.
        """
        _require_editor(user)
        require_flow(review)
        with transaction.atomic():
            key_insight = _completed_key_insight(review)
            items = key_insight.items.select_for_update()
            if items.filter(state=KeyInsightItemState.IN_REVIEW).exists():
                raise ValidationError(
                    {"detail": "Points are in review. Award or close the bounty first."}
                )
            now = timezone.now()
            items.filter(state=KeyInsightItemState.NEEDS_REVIEW).update(
                state=KeyInsightItemState.CLEAR,
                state_changed_by=user,
                state_changed_at=now,
                updated_date=now,
            )
            key_insight.finished_by = user
            key_insight.finished_at = now
            key_insight.save(
                update_fields=["finished_by", "finished_at", "updated_date"]
            )
            from ai_peer_review.services.ai_review_assessment import (
                assess_ai_review,
            )

            assess_ai_review(review)
        return key_insight

    def reopen(self, review: ProposalReview, user) -> ProposalKeyInsight:
        """Undo "All clear". Points stay as they are."""
        _require_editor(user)
        require_flow(review)
        with transaction.atomic():
            key_insight = _completed_key_insight(review)
            key_insight.finished_by = None
            key_insight.finished_at = None
            key_insight.save(
                update_fields=["finished_by", "finished_at", "updated_date"]
            )
        return key_insight

    def edit_fact(self, review: ProposalReview, user, data: dict) -> ProposalKeyInsight:
        """
        Editors, moderators and the proposal's authors set a fact's value. An
        empty value hides the fact. Later AI runs keep an edited fact.
        """
        if not (
            is_editor_or_moderator(user)
            or key_insight_view(user, review) == KeyInsightView.AUTHOR
        ):
            raise PermissionDenied("Only editors and the authors can edit facts.")
        require_flow(review)
        label = data.get("label")
        value = data.get("value")
        if label not in FACT_LABELS:
            raise ValidationError(
                {"label": "Must be one of: " + ", ".join(FACT_LABELS)}
            )
        if not isinstance(value, str):
            raise ValidationError({"value": "Must be text."})
        value = value.strip()
        if len(value) > FACT_VALUE_MAX:
            raise ValidationError({"value": f"At most {FACT_VALUE_MAX} characters."})
        with transaction.atomic():
            key_insight = _completed_key_insight(review)
            edited = {
                "label": label,
                "value": value,
                "edited_by_id": user.id,
                "edited_at": timezone.now().isoformat(),
            }
            facts = [f for f in key_insight.facts or [] if f.get("label") != label]
            facts.append(edited)
            key_insight.facts = sort_facts(facts)
            key_insight.save(update_fields=["facts", "updated_date"])
        return key_insight


def sort_facts(facts: list[dict]) -> list[dict]:
    order = {label: i for i, label in enumerate(FACT_LABELS)}
    return sorted(facts, key=lambda f: order.get(f.get("label"), len(order)))


def merge_facts(stored: list[dict], from_run: list[dict]) -> list[dict]:
    """A run's facts, except that a fact a person edited is kept as edited."""
    edited = [f for f in stored or [] if f.get("edited_by_id")]
    edited_labels = {f.get("label") for f in edited}
    return sort_facts(
        edited + [f for f in from_run if f.get("label") not in edited_labels]
    )
