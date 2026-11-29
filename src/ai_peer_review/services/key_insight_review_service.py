"""
Human review of AI key insights: editor marks, review bounty link, reviewers'
checks and the award's outcomes.
"""

import logging
from collections.abc import Iterable, Sequence

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from ai_peer_review.models import (
    KeyInsightCheck,
    KeyInsightItemKind,
    KeyInsightItemState,
    KeyInsightVerdict,
    ProposalKeyInsightItem,
    ProposalReview,
)
from ai_peer_review.services.proposal_review_comment_service import (
    get_proposal_review_ai_expert_comment,
)
from ai_peer_review.services.report_access import user_can_edit_proposal_review
from researchhub_comment.models import RhCommentModel
from review.models import Review

logger = logging.getLogger(__name__)

SUGGESTED_CONFIRMED = "confirmed"
SUGGESTED_NOT_CONFIRMED = "not_confirmed"
SUGGESTED_SPLIT = "split"

OUTCOME_CONFIRMED = "confirmed"
OUTCOME_NOT_CONFIRMED = "not_confirmed"
OUTCOME_STILL_OPEN = "still_open"
AWARD_OUTCOMES = (OUTCOME_CONFIRMED, OUTCOME_NOT_CONFIRMED, OUTCOME_STILL_OPEN)

_OUTCOME_TO_STATE = {
    OUTCOME_CONFIRMED: KeyInsightItemState.CONFIRMED,
    OUTCOME_NOT_CONFIRMED: KeyInsightItemState.NOT_CONFIRMED,
    OUTCOME_STILL_OPEN: KeyInsightItemState.NEEDS_REVIEW,
}

_MAX_ITEM_IDS = 50
_MAX_QUESTION_LENGTH = 1000
_MAX_NOTE_LENGTH = 5000


def suggested_outcome(checks: Iterable[KeyInsightCheck]) -> str | None:
    """
    Outcome to pre-set in the award modal from the reviewers' verdicts.

    "Partly" counts as agree (the note carries the nuance).
    """
    verdicts = {c.verdict for c in checks}
    if not verdicts:
        return None
    if verdicts <= {KeyInsightVerdict.AGREE, KeyInsightVerdict.PARTLY}:
        return SUGGESTED_CONFIRMED
    if verdicts == {KeyInsightVerdict.DISAGREE}:
        return SUGGESTED_NOT_CONFIRMED
    return SUGGESTED_SPLIT


def _parse_id_list(raw, field: str) -> list[int]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValidationError({field: "Must be a list of ids."})
    if len(raw) > _MAX_ITEM_IDS:
        raise ValidationError({field: f"At most {_MAX_ITEM_IDS} items."})
    out: list[int] = []
    for value in raw:
        try:
            out.append(int(value))
        except TypeError, ValueError:
            raise ValidationError({field: f"Invalid id: {value!r}."}) from None
    return list(dict.fromkeys(out))


class KeyInsightReviewService:
    # Editor marks -----------------------------------------------------------

    def set_editor_state(
        self,
        item_id: int,
        user,
        *,
        state: str | None,
        reviewer_question=None,
        reviewer_question_given: bool = False,
    ) -> ProposalKeyInsightItem:
        """Editor sets clear / needs_review / removed (and the question)."""
        with transaction.atomic():
            try:
                item = (
                    ProposalKeyInsightItem.objects.select_for_update()
                    .select_related("key_insight__proposal_review__unified_document")
                    .get(pk=item_id)
                )
            except ProposalKeyInsightItem.DoesNotExist:
                raise NotFound("Key insight item not found.") from None

            review = item.key_insight.proposal_review
            if not user_can_edit_proposal_review(user, review):
                raise PermissionDenied(
                    "Only editors of this proposal's hubs can change key insights."
                )
            if item.state in ProposalKeyInsightItem.LOCKED_STATES:
                raise ValidationError(
                    {"state": f"Item is {item.state} and can no longer be changed."}
                )

            update_fields = ["updated_date"]
            if state is not None:
                if state not in ProposalKeyInsightItem.EDITOR_STATES:
                    raise ValidationError(
                        {
                            "state": "Must be one of: "
                            + ", ".join(ProposalKeyInsightItem.EDITOR_STATES)
                        }
                    )
                if (
                    state == KeyInsightItemState.NEEDS_REVIEW
                    and item.kind == KeyInsightItemKind.ADMINISTRATIVE
                ):
                    raise ValidationError(
                        {
                            "state": (
                                "Administrative points go to the author, not to "
                                "reviewers."
                            )
                        }
                    )
                item.state = state
                update_fields.append("state")
            if reviewer_question_given:
                if reviewer_question is not None and not isinstance(
                    reviewer_question, str
                ):
                    raise ValidationError({"reviewer_question": "Must be text."})
                question = (reviewer_question or "").strip()
                if len(question) > _MAX_QUESTION_LENGTH:
                    raise ValidationError(
                        {
                            "reviewer_question": (
                                f"At most {_MAX_QUESTION_LENGTH} characters."
                            )
                        }
                    )
                item.reviewer_question = question or None
                update_fields.append("reviewer_question")
            item.save(update_fields=update_fields)
        return item

    # Bounty link ------------------------------------------------------------

    def link_items_to_bounty(self, bounty, raw_item_ids) -> list[int]:
        """
        Link key insight items to a new review bounty and set them in review.

        Items must belong to an AI review of the bounty's document and be
        ``clear`` or ``needs_review``. Call inside the bounty's transaction: a
        ValidationError rolls the bounty back.
        """
        item_ids = _parse_id_list(raw_item_ids, "key_insight_item_ids")
        if not item_ids:
            return []
        items = list(
            ProposalKeyInsightItem.objects.select_for_update()
            .select_related("key_insight__proposal_review")
            .filter(pk__in=item_ids)
        )
        found = {i.id for i in items}
        missing = [i for i in item_ids if i not in found]
        if missing:
            raise ValidationError(
                {"key_insight_item_ids": f"Unknown key insight items: {missing}."}
            )
        for item in items:
            review = item.key_insight.proposal_review
            if review.unified_document_id != bounty.unified_document_id:
                raise ValidationError(
                    {
                        "key_insight_item_ids": (
                            f"Item {item.id} is not on this bounty's document."
                        )
                    }
                )
            if item.kind == KeyInsightItemKind.ADMINISTRATIVE:
                raise ValidationError(
                    {
                        "key_insight_item_ids": (
                            f"Item {item.id} is administrative and cannot be "
                            "sent to reviewers."
                        )
                    }
                )
            if item.state not in (
                KeyInsightItemState.CLEAR,
                KeyInsightItemState.NEEDS_REVIEW,
            ):
                raise ValidationError(
                    {
                        "key_insight_item_ids": (
                            f"Item {item.id} is {item.state} and cannot be "
                            "added to a bounty."
                        )
                    }
                )
        ProposalKeyInsightItem.objects.filter(pk__in=item_ids).update(
            bounty=bounty,
            state=KeyInsightItemState.IN_REVIEW,
            updated_date=timezone.now(),
        )
        return item_ids

    # Reviewers' checks ------------------------------------------------------

    def save_checks(self, user, comment_id, raw_checks) -> list[KeyInsightCheck]:
        """Save (or replace) the review author's verdicts on in-review items."""
        try:
            comment = RhCommentModel.objects.select_related("thread").get(
                pk=int(comment_id)
            )
        except TypeError, ValueError:
            raise ValidationError({"comment_id": "Must be an id."}) from None
        except RhCommentModel.DoesNotExist:
            raise NotFound("Comment not found.") from None
        if comment.created_by_id != user.id:
            raise PermissionDenied("Only the review's author can save its checks.")
        if comment.is_removed:
            raise ValidationError({"comment_id": "Comment is removed."})

        if not isinstance(raw_checks, list) or not raw_checks:
            raise ValidationError({"checks": "Must be a non-empty list."})
        if len(raw_checks) > _MAX_ITEM_IDS:
            raise ValidationError({"checks": f"At most {_MAX_ITEM_IDS} checks."})

        parsed: dict[int, tuple[str, str]] = {}
        for row in raw_checks:
            if not isinstance(row, dict):
                raise ValidationError({"checks": "Each check must be an object."})
            try:
                item_id = int(row.get("item_id"))
            except TypeError, ValueError:
                raise ValidationError({"checks": "item_id must be an id."}) from None
            verdict = row.get("verdict")
            if verdict not in KeyInsightVerdict.values:
                raise ValidationError(
                    {"checks": f"verdict must be one of {KeyInsightVerdict.values}."}
                )
            note = row.get("note") or ""
            if not isinstance(note, str):
                raise ValidationError({"checks": "note must be text."})
            if len(note) > _MAX_NOTE_LENGTH:
                raise ValidationError(
                    {"checks": f"note is limited to {_MAX_NOTE_LENGTH} characters."}
                )
            parsed[item_id] = (verdict, note.strip())

        unified_document = comment.unified_document
        ud_id = unified_document.id if unified_document is not None else None
        items = {
            i.id: i
            for i in ProposalKeyInsightItem.objects.select_related("bounty").filter(
                pk__in=parsed.keys()
            )
        }
        for item_id in parsed:
            item = items.get(item_id)
            if item is None:
                raise ValidationError({"checks": f"Unknown item {item_id}."})
            if (
                item.state != KeyInsightItemState.IN_REVIEW
                or item.bounty is None
                or item.bounty.unified_document_id != ud_id
            ):
                raise ValidationError(
                    {
                        "checks": (
                            f"Item {item_id} is not in review on a bounty on "
                            "this document."
                        )
                    }
                )

        saved: list[KeyInsightCheck] = []
        with transaction.atomic():
            for item_id, (verdict, note) in parsed.items():
                check, _ = KeyInsightCheck.objects.update_or_create(
                    item_id=item_id,
                    comment=comment,
                    defaults={"user": user, "verdict": verdict, "note": note},
                )
                saved.append(check)
        return saved

    # Award ------------------------------------------------------------------

    def parse_award_outcomes(self, bounty, raw_outcomes) -> list[tuple[int, str]]:
        """
        Validate ``key_insight_outcomes`` before the payout runs.

        Each item must be linked to this bounty and still be in review.
        """
        if raw_outcomes is None:
            return []
        if not isinstance(raw_outcomes, list):
            raise ValidationError({"key_insight_outcomes": "Must be a list."})
        parsed: dict[int, str] = {}
        for row in raw_outcomes:
            if not isinstance(row, dict):
                raise ValidationError(
                    {"key_insight_outcomes": "Each outcome must be an object."}
                )
            try:
                item_id = int(row.get("item_id"))
            except TypeError, ValueError:
                raise ValidationError(
                    {"key_insight_outcomes": "item_id must be an id."}
                ) from None
            outcome = row.get("outcome")
            if outcome not in AWARD_OUTCOMES:
                raise ValidationError(
                    {
                        "key_insight_outcomes": (
                            f"outcome must be one of {AWARD_OUTCOMES}."
                        )
                    }
                )
            parsed[item_id] = outcome
        if not parsed:
            return []
        items = {
            i.id: i
            for i in ProposalKeyInsightItem.objects.filter(
                pk__in=parsed.keys(), bounty=bounty
            )
        }
        for item_id in parsed:
            item = items.get(item_id)
            if item is None:
                raise ValidationError(
                    {"key_insight_outcomes": f"Item {item_id} is not on this bounty."}
                )
            if item.state != KeyInsightItemState.IN_REVIEW:
                raise ValidationError(
                    {
                        "key_insight_outcomes": (
                            f"Item {item_id} is {item.state}, not in review."
                        )
                    }
                )
        return list(parsed.items())

    def apply_award_outcomes(
        self, outcomes: Sequence[tuple[int, str]], user
    ) -> list[ProposalKeyInsightItem]:
        """
        Set item states from the award. Call inside the award's transaction.

        Sets the AI review assessed once none of its items is still open.
        """
        if not outcomes:
            return []
        now = timezone.now()
        items = list(
            ProposalKeyInsightItem.objects.select_for_update()
            .select_related("key_insight__proposal_review")
            .filter(pk__in=[item_id for item_id, _ in outcomes])
        )
        by_id = {i.id: i for i in items}
        reviews: dict[int, ProposalReview] = {}
        for item_id, outcome in outcomes:
            item = by_id[item_id]
            item.state = _OUTCOME_TO_STATE[outcome]
            if outcome == OUTCOME_STILL_OPEN:
                item.decided_by = None
                item.decided_at = None
            else:
                item.decided_by = user
                item.decided_at = now
            item.save(
                update_fields=["state", "decided_by", "decided_at", "updated_date"]
            )
            review = item.key_insight.proposal_review
            reviews[review.id] = review

        for review in reviews.values():
            still_open = ProposalKeyInsightItem.objects.filter(
                key_insight__proposal_review=review,
                state__in=ProposalKeyInsightItem.OPEN_STATES,
            ).exists()
            if not still_open:
                self._mark_ai_review_assessed(review)
        return items

    @staticmethod
    def _mark_ai_review_assessed(review: ProposalReview) -> None:
        # Imported here: feed views import serializers that import this module.
        from feed.views.funding_cache_mixin import FundingCacheMixin

        comment = get_proposal_review_ai_expert_comment(review)
        if comment is None:
            return
        updated = Review.objects.filter(
            content_type=ContentType.objects.get_for_model(RhCommentModel),
            object_id=comment.id,
            is_assessed=False,
        ).update(is_assessed=True)
        if updated:
            transaction.on_commit(FundingCacheMixin.invalidate_funding_feed_cache)
