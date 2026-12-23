import logging

from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from notification.models import Notification
from notification.services import NotificationService
from purchase.related_models.grant_application_model import GrantApplication
from purchase.related_models.purchase_model import Purchase
from reputation.related_models.bounty import BountySolution
from review.models.review_model import Review
from user.models import User

logger = logging.getLogger(__name__)


def _schedule_key_insights_after_assessed_update(comment, updated: int) -> None:
    """Enqueue key insights after bulk-marking reviews assessed."""
    if not updated:
        return
    try:
        ud = comment.unified_document
    except Exception:
        ud = None
    if ud is None:
        return
    uid = ud.id

    def _enqueue(u=uid):
        from ai_peer_review.tasks import schedule_key_insights_for_ud

        schedule_key_insights_for_ud(u)

    transaction.on_commit(_enqueue)


def _mark_assessed(comment) -> None:
    review_ids = list(
        comment.reviews.filter(is_assessed=False).values_list("id", flat=True)
    )
    if not review_ids:
        return
    updated = Review.objects.filter(id__in=review_ids, is_assessed=False).update(
        is_assessed=True
    )
    _schedule_key_insights_after_assessed_update(comment, updated)
    if updated:
        send_held_review_notices(comment, review_ids)


def send_held_review_notices(comment, review_ids) -> None:
    """
    With the editor flow on, the "new review" notices wait for the award or
    tip (plan 13). Also runs with the setting off, for reviews posted while it
    was on. Sent once: a notice already sent at post time is skipped. Best
    effort, in a savepoint so a failure never breaks the award.
    """
    from researchhub_comment.signals import send_review_comment_notification

    try:
        with transaction.atomic():
            send_review_comment_notification(comment)
            for review in Review.objects.filter(id__in=review_ids):
                notify_grant_owners(review, once=True)
    except Exception:
        logger.exception("Failed to send held review notices for %s", comment.id)


def _send_comment_notice_of_assessed_review(review) -> None:
    """A review created already assessed (the AI review): its comment's notice."""
    from researchhub_comment.signals import send_review_comment_notification

    try:
        with transaction.atomic():
            if review.content_type.model != "rhcommentmodel":
                return
            comment = review.item
            if comment is not None:
                send_review_comment_notification(comment)
    except Exception:
        logger.exception("Failed to send the review notice for Review %s", review.id)


@receiver(post_save, sender=Purchase, dispatch_uid="review_assessed_on_purchase")
def mark_review_assessed_on_purchase(sender, instance, created, **kwargs):
    if not created:
        return
    if instance.content_type.model != "rhcommentmodel":
        return
    if not User.is_rh_community_account(instance.user):
        return
    comment = instance.item
    if comment is None:
        return
    _mark_assessed(comment)


@receiver(
    post_save, sender=BountySolution, dispatch_uid="review_assessed_on_bounty_award"
)
def mark_review_assessed_on_bounty_award(sender, instance, **kwargs):
    if instance.status != BountySolution.Status.AWARDED:
        return
    if instance.content_type.model != "rhcommentmodel":
        return
    if not User.is_rh_community_account(instance.bounty.created_by):
        return
    comment = instance.item
    if comment is None:
        return
    _mark_assessed(comment)


def _queue_editor_notices(review_id: int) -> None:
    from ai_peer_review.tasks import notify_editors_of_review

    transaction.on_commit(
        lambda: notify_editors_of_review.delay(review_id), robust=True
    )


@receiver(
    post_save,
    sender=Review,
    dispatch_uid="notify_grant_owner_on_proposal_review",
)
def notify_grant_owner_on_proposal_review(sender, instance, created, **kwargs):
    """Notify RFP owners when a peer-review score is created on a linked proposal."""
    if not created or not instance.unified_document_id:
        return
    from ai_peer_review.services.editor_flow import review_notices_wait_for_award

    if review_notices_wait_for_award(instance.unified_document_id):
        if not instance.is_assessed:
            _queue_editor_notices(instance.id)
            return
        _send_comment_notice_of_assessed_review(instance)
    notify_grant_owners(instance)


def notify_grant_owners(instance, once: bool = False) -> None:
    try:
        applications = (
            GrantApplication.objects.filter(
                preregistration_post__unified_document_id=instance.unified_document_id
            )
            .select_related("grant", "grant__created_by")
            .distinct()
        )

        action_user = instance.created_by
        if not action_user:
            return

        notifications = NotificationService()
        notified_recipient_ids = set()

        for application in applications:
            recipient = application.grant.created_by
            if (
                not recipient
                or recipient == action_user
                or recipient.id in notified_recipient_ids
            ):
                continue

            send = notifications.send_once if once else notifications.try_send
            send(
                Notification.PROPOSAL_PEER_REVIEW,
                recipient=recipient,
                action_user=action_user,
                item=instance,
                unified_document=instance.unified_document,
            )
            notified_recipient_ids.add(recipient.id)
    except Exception:
        logger.exception(
            "Failed to send PROPOSAL_PEER_REVIEW notification for Review %s",
            instance.id,
        )
