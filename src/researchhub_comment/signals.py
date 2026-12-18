import time
from datetime import UTC, datetime
from logging import Logger

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Q
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.template.loader import render_to_string

from mailing_list.services import EMAIL_PREVIEW_LENGTH
from mailing_list.tasks import send_message_email
from notification.models import Notification
from notification.services import NotificationService
from purchase.related_models.fundraise_model import Fundraise
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from reputation.distributions import create_preregistration_update_reward_distribution
from reputation.distributor import Distributor
from reputation.related_models.distribution import Distribution as DistributionModel
from researchhub_comment.constants.rh_comment_thread_types import (
    AUTHOR_UPDATE,
    COMMUNITY_REVIEW,
)
from researchhub_comment.models import RhCommentModel
from researchhub_comment.services.comment_html_service import render_comment_html
from researchhub_document.related_models.constants.document_type import PREREGISTRATION
from researchhub_document.related_models.researchhub_post_model import ResearchhubPost
from researchhub_document.services.work_cover_service_for_email import build_work_cover
from user.related_models.user_model import User

logger = Logger(__name__)

PREREGISTRATION_UPDATE_REWARD_AMOUNT_USD = 50


@receiver(
    post_save, sender=RhCommentModel, dispatch_uid="create_rh_comment_notifiation"
)
def create_thread_notification(sender, instance, created, **kwargs):
    if created and _review_notice_waits_for_award(instance):
        return
    if created:
        creator = instance.created_by
        if instance.parent:
            notification_type = Notification.COMMENT_ON_COMMENT
        else:
            notification_type = Notification.COMMENT

        notifications = NotificationService()
        for recipient in instance.users_to_notify:
            if recipient and recipient != creator:
                notifications.send(
                    notification_type,
                    recipient=recipient,
                    action_user=creator,
                    item=instance,
                    unified_document=instance.unified_document,
                )


def _review_notice_waits_for_award(comment) -> bool:
    """A proposal review's notice is sent when it is awarded (setting on)."""
    if comment.comment_type != COMMUNITY_REVIEW or comment.parent_id is not None:
        return False
    from ai_peer_review.services.editor_flow import (
        editor_flow_off,
        review_notices_wait_for_award,
    )

    if editor_flow_off():
        return False
    unified_document = comment.unified_document
    return review_notices_wait_for_award(getattr(unified_document, "id", None))


def send_review_comment_notification(comment) -> None:
    """The notice held back at post time, now that the review is awarded."""
    notifications = NotificationService()
    for recipient in comment.users_to_notify:
        if recipient and recipient != comment.created_by:
            notifications.send_once(
                Notification.COMMENT,
                recipient=recipient,
                action_user=comment.created_by,
                item=comment,
                unified_document=comment.unified_document,
            )


@receiver(
    post_save, sender=RhCommentModel, dispatch_uid="create_author_update_notification"
)
def create_author_update_notification(sender, instance, created, **kwargs):
    """
    Signal handler for creating author update notifications when update comments
    are created on preregistrations.
    """
    if not created:
        logger.debug("Not a new comment")
        return

    if instance.thread.thread_type != AUTHOR_UPDATE:
        logger.debug("Not an author update thread")
        return

    if not instance.is_root_comment:
        logger.debug("Not a top-level author update")
        return

    try:
        _create_author_update_notification(instance)
    except Exception as e:
        logger.error(f"Failed to create author update notification: {e}")


def _create_author_update_notification(comment: RhCommentModel) -> None:
    """Notify followers and RFP creators and contacts of a preregistration update."""
    document = comment.unified_document.get_document()

    if not (
        isinstance(document, ResearchhubPost)
        and document.document_type == PREREGISTRATION
    ):
        logger.debug("Not a preregistration")
        return

    if comment.created_by_id != document.created_by_id:
        logger.debug("Author update was not created by the preregistration author")
        return

    author = comment.created_by
    recipients = (
        User.objects.filter(
            Q(
                following__content_type=ContentType.objects.get_for_model(document),
                following__object_id=document.id,
            )
            | Q(grants__applications__preregistration_post=document)
            | Q(grant_contacts__applications__preregistration_post=document)
        )
        .exclude(id=author.id)
        .distinct()
    )

    recipient_emails = [recipient.email for recipient in recipients]
    notifications = NotificationService()
    for recipient in recipients:
        notifications.send(
            Notification.PREREGISTRATION_UPDATE,
            recipient=recipient,
            action_user=author,
            item=comment,
            unified_document=comment.unified_document,
        )

    if recipient_emails:
        subject = f"{author.public_full_name} just shared an update on {document.title}"
        message = render_to_string(
            "email_activity_card.html",
            {
                "author": author.author_profile,
                "is_author": True,
                "action": "Posted an update",
                "created_date": comment.created_date,
                "body": render_comment_html(comment, max_length=EMAIL_PREVIEW_LENGTH),
                "cover": build_work_cover(document),
            },
        )
        link = comment.unified_document.frontend_view_link()
        transaction.on_commit(
            lambda: send_message_email.delay(
                recipient_emails, subject, message, link=link, is_html=True
            ),
            robust=True,
        )


@receiver(
    post_save, sender=RhCommentModel, dispatch_uid="reward_preregistration_update"
)
def reward_preregistration_update(sender, instance, created, **kwargs):
    """
    Reward preregistration authors with $50 USD in RSC when they post an
    author update on a preregistration with a COMPLETED fundraise, provided
    they received a monthly reminder this calendar month and haven't already
    been rewarded this month for that fundraise.
    """
    if not created:
        return

    if instance.thread.thread_type != AUTHOR_UPDATE:
        return

    try:
        _reward_preregistration_update(instance)
    except Exception as e:
        logger.error(f"Failed to reward preregistration update: {e}")


def _reward_preregistration_update(comment: RhCommentModel):
    document = comment.unified_document.get_document()

    if not (
        isinstance(document, ResearchhubPost)
        and document.document_type == PREREGISTRATION
    ):
        return

    author = comment.created_by

    if document.created_by_id != author.id:
        return

    unified_document = comment.unified_document
    now = datetime.now(UTC)

    fundraise_ct = ContentType.objects.get_for_model(Fundraise)

    try:
        with transaction.atomic():
            # Lock the earliest completed fundraise row
            fundraise = (
                Fundraise.objects.select_for_update()
                .filter(
                    unified_document=unified_document,
                    created_by=author,
                    status=Fundraise.COMPLETED,
                )
                .order_by("created_date")
                .first()
            )

            if not fundraise:
                return

            completed_fundraise_ids = list(
                Fundraise.objects.filter(
                    unified_document=unified_document,
                    created_by=author,
                    status=Fundraise.COMPLETED,
                ).values_list("id", flat=True)
            )

            reminder_sent = Notification.objects.filter(
                notification_type=Notification.PREREGISTRATION_UPDATE_REMINDER,
                recipient=author,
                content_type=fundraise_ct,
                object_id__in=completed_fundraise_ids,
                created_date__year=now.year,
                created_date__month=now.month,
            ).exists()

            if not reminder_sent:
                return

            already_rewarded = DistributionModel.objects.filter(
                recipient=author,
                distribution_type="PREREGISTRATION_UPDATE_REWARD",
                proof_item_content_type=fundraise_ct,
                proof_item_object_id__in=completed_fundraise_ids,
                created_date__year=now.year,
                created_date__month=now.month,
            ).exists()

            if already_rewarded:
                return

            rsc_amount = RscExchangeRate.usd_to_rsc(
                PREREGISTRATION_UPDATE_REWARD_AMOUNT_USD
            )
            distribution = create_preregistration_update_reward_distribution(rsc_amount)
            distributor = Distributor(
                distribution=distribution,
                recipient=author,
                db_record=fundraise,
                timestamp=time.time(),
            )
            distributor.distribute()
    except Exception as e:
        logger.error(f"Failed to distribute preregistration update reward: {e}")
