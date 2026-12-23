from ai_peer_review.services.editor_flow import document_in_editor_flow
from notification.models import Notification
from notification.services import NotificationService
from review.models.review_model import Review
from user.models import User


class EditorReviewNoticeService:
    """Tell every hub editor that a person reviewed a new-flow proposal."""

    def __init__(self, notifications: NotificationService | None = None) -> None:
        self._notifications = notifications or NotificationService()

    def send(self, review_id: int) -> int:
        review = (
            Review.objects.select_related("created_by", "unified_document")
            .filter(pk=review_id)
            .first()
        )
        if review is None or review.created_by is None:
            return 0
        if not document_in_editor_flow(review.unified_document_id):
            return 0
        ai_user = User.objects.get_ai_expert_account()
        if ai_user is not None and review.created_by_id == ai_user.id:
            return 0

        post = review.unified_document.posts.first()
        if post is None:
            return 0
        # The proposal's authors hear about a review only once it is awarded.
        skipped = {review.created_by_id, post.created_by_id}
        skipped.update(post.authors.values_list("user_id", flat=True))

        sent = 0
        for editor in User.objects.editors().filter(is_active=True):
            if editor.id in skipped:
                continue
            notice = self._notifications.send_once(
                Notification.PROPOSAL_REVIEW_POSTED,
                recipient=editor,
                action_user=review.created_by,
                item=review,
                unified_document=review.unified_document,
            )
            sent += notice is not None
        return sent
