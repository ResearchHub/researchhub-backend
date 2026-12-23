"""
The award decides each point on a review bounty, behind the editor flow
setting.

``approve_bounty`` takes today's list of solutions, or ``{"solutions": [..],
"key_insight_outcomes": [{"item_id": 12, "outcome": "confirmed" |
"not_confirmed"}]}``. While a bounty has points in review, every award
must give an outcome for each point a reviewer answered. Points nobody
answered may be left out: they go back to the editor as ``needs_review``.
The outcomes are checked before any payout and saved in the same
transaction.
"""

from collections.abc import Iterable
from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from ai_peer_review.models import (
    KeyInsightCheck,
    KeyInsightItemState,
    KeyInsightVerdict,
    ProposalKeyInsightItem,
    ProposalReview,
)
from ai_peer_review.services.editor_flow import editor_flow_enabled, require_flow
from ai_peer_review.services.review_bounty_points import (
    return_points_of_closed_bounty,
)
from review.models import Review

FIELD = "key_insight_outcomes"
DECIDABLE_STATES = (KeyInsightItemState.NEEDS_REVIEW, KeyInsightItemState.IN_REVIEW)
OUTCOMES = {
    "confirmed": KeyInsightItemState.CONFIRMED,
    "not_confirmed": KeyInsightItemState.NOT_CONFIRMED,
}


@dataclass
class AwardOutcomes:
    items: list[ProposalKeyInsightItem]
    states: dict[int, str]
    # Set on an award: its points left without an outcome go back to the
    # editor once the decisions are saved.
    bounty: object | None = None


def split_award_body(data):
    """Today's list of solutions, or the object with solutions and outcomes."""
    if isinstance(data, dict):
        return data.get("solutions"), data.get(FIELD)
    return data, None


def _error(message: str) -> ValidationError:
    return ValidationError({FIELD: message})


def prepare_award_outcomes(bounty, raw) -> AwardOutcomes | None:
    """
    Check the outcomes before any payout. Call inside the award's
    transaction. None when there is nothing to decide: the award goes on
    exactly as before.
    """
    items = list(
        ProposalKeyInsightItem.objects.select_for_update()
        .select_related("key_insight__proposal_review")
        .filter(bounty_id=bounty.id, state=KeyInsightItemState.IN_REVIEW)
        .order_by("id")
    )
    if not items:
        if raw:
            raise _error("This bounty has no points in review.")
        return None
    if not editor_flow_enabled(items[0].key_insight.proposal_review):
        if raw:
            raise PermissionDenied("The editor flow is off for this proposal.")
        # The setting was turned off after the points went on this bounty:
        # give them back as marked, so they are not stuck in review.
        return_points_of_closed_bounty(bounty)
        return None
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise _error("Give an outcome for every answered point.")

    states: dict[int, str] = {}
    for row in raw:
        if not isinstance(row, dict):
            raise _error("Each outcome is {item_id, outcome}.")
        item_id = row.get("item_id")
        outcome = row.get("outcome")
        if outcome not in OUTCOMES:
            raise _error("An outcome is confirmed or not_confirmed.")
        if item_id in states:
            raise _error(f"Point {item_id} has two outcomes.")
        states[item_id] = OUTCOMES[outcome]
    expected = {item.id for item in items}
    extra = sorted(set(states) - expected, key=str)
    if extra:
        raise _error(f"Not in review on this bounty: {extra}.")
    answered = set(
        KeyInsightCheck.objects.filter(item__in=items).values_list("item_id", flat=True)
    )
    missing = sorted(answered - set(states))
    if missing:
        raise _error(f"Give an outcome for every answered point. Missing: {missing}.")
    decided = [item for item in items if item.id in states]
    return AwardOutcomes(items=decided, states=states, bounty=bounty)


def refuse_star_reviews(outcomes: AwardOutcomes | None, solutions: list) -> None:
    """
    A bounty with points in review pays for answers. A review with stars that
    stays out of the proposal's score is rewarded with a tip instead.
    """
    if outcomes is None:
        return
    comment_ids = [
        solution.get("object_id")
        for solution in solutions
        if solution.get("content_type") == "rhcommentmodel"
    ]
    if Review.objects.filter(
        content_type__model="rhcommentmodel",
        object_id__in=comment_ids,
        counts_in_score=False,
        score__isnull=False,
    ).exists():
        raise ValidationError(
            {"detail": "A review with stars can be tipped, not awarded this bounty."}
        )


def apply_award_outcomes(outcomes: AwardOutcomes | None, user) -> None:
    """
    Save the decisions with who and when. On an award, the bounty's points
    nobody answered (left without an outcome) go back as ``needs_review``.
    """
    if outcomes is None:
        return
    now = timezone.now()
    for item in outcomes.items:
        item.state = outcomes.states[item.id]
        item.decided_by = user
        item.decided_at = now
        item.state_changed_by = user
        item.state_changed_at = now
        item.updated_date = now
    ProposalKeyInsightItem.objects.bulk_update(
        outcomes.items,
        [
            "state",
            "decided_by",
            "decided_at",
            "state_changed_by",
            "state_changed_at",
            "updated_date",
        ],
    )
    if outcomes.bounty is not None:
        return_points_of_closed_bounty(outcomes.bounty)


def queue_answer_summaries(bounty_id: int) -> None:
    """
    After the award commits, summarize the answers on the awarded reviews.
    One small query; nothing is queued for a bounty without answers.
    """
    if not KeyInsightCheck.objects.filter(item__bounty_id=bounty_id).exists():
        return
    from ai_peer_review.tasks import summarize_awarded_answers

    transaction.on_commit(lambda: summarize_awarded_answers.delay(bounty_id))


def suggested_outcome(checks: Iterable[KeyInsightCheck]) -> str | None:
    """
    The pre-set in the award modal: the majority of verdicts ("partly" counts
    as valid). A tie, or no answers, pre-sets nothing.
    """
    valid = not_valid = 0
    for check in checks:
        if check.verdict == KeyInsightVerdict.DISAGREE:
            not_valid += 1
        elif check.verdict in (KeyInsightVerdict.AGREE, KeyInsightVerdict.PARTLY):
            valid += 1
    if valid > not_valid:
        return "confirmed"
    if not_valid > valid:
        return "not_confirmed"
    return None


def decide_points(review: ProposalReview, user, raw) -> AwardOutcomes:
    """
    Decide points without an award, for example when the Foundation tips a
    review. Any subset of the points still open, ``in_review`` (bounty open
    or in assessment) or ``needs_review`` (bounty expired or cancelled),
    with or without reviewers' answers. It does not close or pay the bounty.
    """
    require_flow(review)
    if not isinstance(raw, list) or not raw:
        raise _error("Give at least one {item_id, outcome}.")
    with transaction.atomic():
        ProposalReview.objects.select_for_update().filter(pk=review.id).first()
        states: dict[int, str] = {}
        for row in raw:
            if not isinstance(row, dict) or row.get("outcome") not in OUTCOMES:
                raise _error("Each outcome: confirmed or not_confirmed.")
            item_id = row.get("item_id")
            if isinstance(item_id, bool) or not isinstance(item_id, int):
                raise _error(f"Invalid id: {item_id!r}.")
            if item_id in states:
                raise _error(f"Point {item_id} has two outcomes.")
            states[item_id] = OUTCOMES[row["outcome"]]
        items = list(
            ProposalKeyInsightItem.objects.select_for_update(of=("self",))
            .select_related("key_insight")
            .filter(pk__in=states, key_insight__proposal_review=review)
            .order_by("id")
        )
        missing = sorted(set(states) - {item.id for item in items})
        if missing:
            raise _error(f"Not on this proposal: {missing}.")
        for item in items:
            if not item.is_active or item.state not in DECIDABLE_STATES:
                raise _error(f"Point {item.id} cannot be decided ({item.state}).")
        outcomes = AwardOutcomes(items=items, states=states)
        apply_award_outcomes(outcomes, user)
        transaction.on_commit(lambda: _queue_review_summaries(review.id))
    return outcomes


def _queue_review_summaries(review_id: int) -> None:
    from ai_peer_review.tasks import summarize_decided_answers

    summarize_decided_answers.delay(review_id)
