from enum import StrEnum

from ai_peer_review.models import ProposalReview, RFPSummary
from user.models import User


def is_editor_or_moderator(user) -> bool:
    if not user.is_authenticated:
        return False
    if getattr(user, "moderator", False):
        return True
    return user.is_hub_editor()


def user_can_view_proposal_review(user, _review: ProposalReview) -> bool:
    return is_editor_or_moderator(user)


def user_can_view_rfp_summary(user, _summary: RFPSummary) -> bool:
    return is_editor_or_moderator(user)


class KeyInsightView(StrEnum):
    """How much of a proposal's key insights a reader receives."""

    PUBLIC = "public"
    AUTHOR = "author"
    FULL = "full"


def key_insight_view(user, review: ProposalReview) -> KeyInsightView:
    """
    FULL for any hub editor, moderators and the Foundation account; AUTHOR
    for the proposal's creator and credited authors; PUBLIC for everyone else.
    """
    if user is None or not getattr(user, "is_authenticated", False):
        return KeyInsightView.PUBLIC
    if is_editor_or_moderator(user) or User.is_rh_community_account(user):
        return KeyInsightView.FULL
    post = review.unified_document.posts.order_by("id").first()
    if post is not None and (
        post.created_by_id == user.id or post.authors.filter(user_id=user.id).exists()
    ):
        return KeyInsightView.AUTHOR
    return KeyInsightView.PUBLIC
