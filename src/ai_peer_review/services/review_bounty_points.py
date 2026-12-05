"""
Key insight points on a review bounty, behind the editor flow setting.

- The Foundation or a moderator opens a review bounty with points, or adds
  points to the open one. The points go ``in_review`` and link to it.
- One open review bounty per proposal.
- When the bounty expires or is cancelled, its points go back to
  ``needs_review`` and can go on the next bounty.
"""

from dataclasses import dataclass, field

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from ai_peer_review.models import (
    KeyInsightItemState,
    ProposalKeyInsightItem,
    ProposalReview,
)
from ai_peer_review.services.editor_flow import (
    QUESTION_MAX,
    require_flow,
)
from reputation.models import Bounty

IDS_FIELD = "key_insight_item_ids"
QUESTIONS_FIELD = "key_insight_questions"
MAX_POINTS = 20
_LINKABLE = (KeyInsightItemState.CLEAR, KeyInsightItemState.NEEDS_REVIEW)


@dataclass
class BountyPoints:
    review: ProposalReview
    items: list[ProposalKeyInsightItem]
    questions: dict[int, str | None] = field(default_factory=dict)


def _error(message: str) -> ValidationError:
    return ValidationError({IDS_FIELD: message})


def _parse_ids(raw) -> list[int]:
    if not isinstance(raw, list) or not raw:
        raise _error("Must be a non-empty list of ids.")
    if len(raw) > MAX_POINTS:
        raise _error(f"At most {MAX_POINTS} points.")
    ids = []
    for value in raw:
        if isinstance(value, bool) or not isinstance(value, int):
            raise _error(f"Invalid id: {value!r}.")
        ids.append(value)
    return list(dict.fromkeys(ids))


def _parse_questions(raw, ids: list[int]) -> dict[int, str | None]:
    """Questions edited in the bounty form, by point id."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValidationError({QUESTIONS_FIELD: "Must be an object of id: text."})
    out: dict[int, str | None] = {}
    for key, value in raw.items():
        try:
            item_id = int(key)
        except TypeError, ValueError:
            raise ValidationError({QUESTIONS_FIELD: f"Invalid id: {key!r}."}) from None
        if item_id not in ids:
            raise ValidationError(
                {QUESTIONS_FIELD: f"Point {item_id} is not in {IDS_FIELD}."}
            )
        if value is not None and not isinstance(value, str):
            raise ValidationError({QUESTIONS_FIELD: "Each question must be text."})
        value = (value or "").strip()
        if len(value) > QUESTION_MAX:
            raise ValidationError(
                {QUESTIONS_FIELD: f"At most {QUESTION_MAX} characters each."}
            )
        out[item_id] = value or None
    return out


def open_review_bounty(
    unified_document_id: int, *, taking_reviews: bool = False
) -> Bounty | None:
    """
    The proposal's open review bounty. With ``taking_reviews``, only while its
    deadline is ahead: the expiry job moves a bounty to assessment some time
    after the deadline, and a point added in between would get no reviews.
    """
    bounties = Bounty.objects.filter(
        unified_document_id=unified_document_id,
        bounty_type=Bounty.Type.REVIEW,
        parent__isnull=True,
        status=Bounty.OPEN,
    )
    if taking_reviews:
        bounties = bounties.filter(
            Q(expiration_date__isnull=True) | Q(expiration_date__gt=timezone.now())
        )
    return bounties.order_by("id").first()


def _load(raw_ids, raw_questions, review: ProposalReview | None) -> BountyPoints:
    """
    The points, locked, checked: one AI review, the setting on, the check not
    finished, each point active and ``clear`` or ``needs_review``.
    """
    ids = _parse_ids(raw_ids)
    questions = _parse_questions(raw_questions, ids)
    items = list(
        ProposalKeyInsightItem.objects.select_for_update()
        .select_related("key_insight__proposal_review")
        .filter(pk__in=ids)
        .order_by("id")
    )
    missing = sorted(set(ids) - {i.id for i in items})
    if missing:
        raise _error(f"Unknown points: {missing}.")
    reviews = {i.key_insight.proposal_review_id for i in items}
    if len(reviews) != 1:
        raise _error("All points must be from one proposal.")
    found = items[0].key_insight.proposal_review
    if review is not None and found.id != review.id:
        raise _error("The points are not on this proposal.")
    # One request per proposal at a time: two people opening a review bounty
    # at once would both see no open bounty and open two.
    ProposalReview.objects.select_for_update().filter(pk=found.id).first()
    require_flow(found)
    if items[0].key_insight.finished_at is not None:
        raise _error("The check is finished. Reopen it first.")
    for item in items:
        if not item.is_active or item.state not in _LINKABLE:
            raise _error(f"Point {item.id} cannot go on a bounty ({item.state}).")
    return BountyPoints(review=found, items=items, questions=questions)


def _link(points: BountyPoints, bounty: Bounty, user) -> None:
    now = timezone.now()
    for item in points.items:
        item.bounty = bounty
        item.state = KeyInsightItemState.IN_REVIEW
        item.state_changed_by = user
        item.state_changed_at = now
        item.updated_date = now
        if item.id in points.questions:
            item.reviewer_question = points.questions[item.id]
    ProposalKeyInsightItem.objects.bulk_update(
        points.items,
        [
            "bounty",
            "state",
            "state_changed_by",
            "state_changed_at",
            "reviewer_question",
            "updated_date",
        ],
    )


def prepare_new_bounty_points(
    raw_ids, raw_questions, bounty_type
) -> BountyPoints | None:
    """
    Check the points sent with a new bounty, before anything is created.
    None when no points were sent: the bounty is created exactly as before.
    Call inside the bounty's transaction.
    """
    if raw_ids is None:
        return None
    if bounty_type != Bounty.Type.REVIEW:
        raise _error("Points go only on a review bounty.")
    points = _load(raw_ids, raw_questions, review=None)
    if open_review_bounty(points.review.unified_document_id) is not None:
        raise _error("A review bounty is open. Add the points to it instead.")
    return points


def link_new_bounty_points(points: BountyPoints | None, bounty: Bounty, user) -> None:
    """Link the checked points to the bounty just created."""
    if points is None:
        return
    if (
        bounty.parent_id is not None
        or bounty.unified_document_id != points.review.unified_document_id
    ):
        raise _error("The points are not on this bounty's proposal.")
    _link(points, bounty, user)


def add_points_to_open_bounty(
    review: ProposalReview, user, raw_ids, raw_questions
) -> Bounty:
    with transaction.atomic():
        points = _load(raw_ids, raw_questions, review=review)
        bounty = open_review_bounty(review.unified_document_id, taking_reviews=True)
        if bounty is None:
            raise _error("No review bounty is taking reviews on this proposal.")
        _link(points, bounty, user)
    return bounty


def return_points_of_closed_bounty(bounty: Bounty) -> int:
    """
    An expired or cancelled review bounty gives its points back to the
    editor as ``needs_review``, without the bounty link.
    """
    now = timezone.now()
    return ProposalKeyInsightItem.objects.filter(
        bounty_id=bounty.id, state=KeyInsightItemState.IN_REVIEW
    ).update(
        state=KeyInsightItemState.NEEDS_REVIEW,
        bounty=None,
        state_changed_by=None,
        state_changed_at=now,
        updated_date=now,
    )
