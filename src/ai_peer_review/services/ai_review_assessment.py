"""
With the editor flow on, a new AI review does not count in ranking until an
editor finishes the check: "All clear", or an award or decision that leaves
no point marked or in review. It then counts from that moment on, and a
re-run or "Reopen" does not change that.
"""

from django.contrib.contenttypes.models import ContentType
from django.db import transaction

from ai_peer_review.models import ProposalReview, Status
from ai_peer_review.services.editor_flow import editor_flow_off
from ai_peer_review.services.proposal_review_comment_service import (
    get_proposal_review_ai_expert_comment,
)
from researchhub_comment.models import RhCommentModel
from review.models import Review
from review.signals.review_signals import send_held_review_notices


def assess_ai_review(review: ProposalReview) -> bool:
    """
    Mark the AI review's score as counted. Sends the "new review" notices
    held until now, and refreshes the funding feed after the commit. No
    key-insights run: the AI review is not one of its inputs.
    """
    comment = get_proposal_review_ai_expert_comment(review)
    if comment is None:
        return False
    review_ids = list(
        Review.objects.filter(
            content_type=ContentType.objects.get_for_model(RhCommentModel),
            object_id=comment.id,
            is_assessed=False,
        ).values_list("id", flat=True)
    )
    if not review_ids:
        return False
    Review.objects.filter(id__in=review_ids).update(is_assessed=True)
    send_held_review_notices(comment, review_ids)
    # Imported here: feed's modules import ai_peer_review at load time.
    from feed.views.funding_cache_mixin import FundingCacheMixin

    transaction.on_commit(FundingCacheMixin.invalidate_funding_feed_cache)
    return True


def ai_review_is_assessed(review: ProposalReview) -> bool | None:
    """
    Whether this review's AI score counts. None until the AI review has
    finished. With the setting off everywhere it is True with no query, as AI
    reviews are then created counted.
    """
    if review.status != Status.COMPLETED:
        return None
    if editor_flow_off():
        return True
    comment = get_proposal_review_ai_expert_comment(review)
    if comment is None:
        return None
    return (
        Review.objects.filter(
            content_type=ContentType.objects.get_for_model(RhCommentModel),
            object_id=comment.id,
            is_removed=False,
        )
        .values_list("is_assessed", flat=True)
        .first()
    )
