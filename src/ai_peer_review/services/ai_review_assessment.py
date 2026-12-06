"""Whether the AI review's score counts in ranking (``Review.is_assessed``)."""

from django.contrib.contenttypes.models import ContentType

from ai_peer_review.models import ProposalReview, Status
from ai_peer_review.services.proposal_review_comment_service import (
    get_proposal_review_ai_expert_comment,
)
from researchhub_comment.models import RhCommentModel
from review.models import Review


def ai_review_is_assessed(review: ProposalReview) -> bool | None:
    """Whether this review's AI score counts. None until the AI review has finished."""
    if review.status != Status.COMPLETED:
        return None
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
