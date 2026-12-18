import logging
from functools import partial

from allauth.account.signals import email_confirmed, user_signed_up
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import F
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django_ses.signals import bounce_received, complaint_received, open_received

from purchase.events import one_off_pass_paid, subscription_invoice_paid
from purchase.related_models.payment_model import PaymentPurpose
from research_ai.models import GeneratedEmail, ResearcherProfileEnrichment
from research_ai.services.recruiting_chat.pass_service import RecruitingPassService
from research_ai.tasks import (
    link_experts_after_signup,
    refresh_researcher_profile,
    screen_comment_task,
)
from researchhub_comment.events import CommentSubmittedEvent, comment_submitted
from user.models import ResearcherProfile

User = get_user_model()
logger = logging.getLogger(__name__)


@receiver(
    post_save,
    sender=User,
    dispatch_uid="link_experts_on_user_created",
)
def on_user_created_link_experts(sender, instance, created, **kwargs):
    """
    When a new user is created, enqueue work to link ``Expert.registered_user`` when
    outreach qualifies.
    """
    if not created:
        return
    email = (getattr(instance, "email", None) or "").strip()
    if not email:
        return
    normalized = email.lower()
    link_experts_after_signup.delay(
        normalized_email=normalized,
        user_id=instance.pk,
    )


@receiver(subscription_invoice_paid, dispatch_uid="research_ai_grant_recruiting_pass")
def grant_recruiting_pass(
    sender: object, payment, subscription, period_start, period_end, **kwargs
) -> None:
    """Grant the pass a subscription's invoice paid for.

    Runs inside the transaction recording the payment: an error here rolls it
    back and Stripe retries the event.
    """
    if payment.purpose != PaymentPurpose.RECRUITING_PASS:
        return
    RecruitingPassService().grant_for_invoice(
        payment, subscription, period_start, period_end
    )


@receiver(one_off_pass_paid, dispatch_uid="research_ai_grant_one_off_pass")
def grant_one_off_pass(sender: object, payment, **kwargs) -> None:
    """Grant the pass of a checkout from before passes were subscriptions.

    Runs inside the transaction recording the payment, like the receiver above.
    """
    RecruitingPassService().grant_for_one_off(payment)


@receiver(user_signed_up, dispatch_uid="research_ai_claim_pass_invites_signup")
def claim_pass_invites_on_signup(sender: object, user, **kwargs) -> None:
    """Claim pass invites for the emails a social sign-up arrived verified."""
    _claim_pass_invites(user)


@receiver(email_confirmed, dispatch_uid="research_ai_claim_pass_invites_confirmed")
def claim_pass_invites_on_confirmed(sender: object, email_address, **kwargs) -> None:
    """Claim pass invites for an email the account has just confirmed."""
    _claim_pass_invites(email_address.user)


def _claim_pass_invites(user) -> None:
    # A failed claim must not fail the sign-up; the invite stays to retry.
    try:
        with transaction.atomic():
            RecruitingPassService().claim_invites(user)
    except Exception:
        logger.exception("could not claim recruiting pass invites (user=%s)", user.pk)


@receiver(comment_submitted, dispatch_uid="research_ai_enqueue_comment_screening")
def enqueue_comment_screening(
    sender: object, event: CommentSubmittedEvent, **kwargs
) -> None:
    """Queue Jev screening for a comment a user posted or edited."""
    screen_comment_task.delay(event.comment_id)


@receiver(open_received)
def handle_ses_open_event(
    sender: object,
    mail_obj: dict | None,
    open_obj: dict | None,
    **kwargs,
) -> None:
    """
    Handle SES open event.
    """
    ses_message_id = (mail_obj or {}).get("messageId", "")
    email = _get_generated_email(ses_message_id)
    if email is None:
        return

    # Set opened timestamp and increment open count.
    open_timestamp = parse_datetime((open_obj or {}).get("timestamp", ""))
    update_kwargs: dict = {"open_count": F("open_count") + 1}
    if email.opened_at is None and open_timestamp:
        update_kwargs["opened_at"] = open_timestamp

    GeneratedEmail.objects.filter(id=email.id).update(**update_kwargs)


@receiver(bounce_received)
def handle_ses_bounce_event(
    sender: object,
    mail_obj: dict | None,
    bounce_obj: dict | None,
    **kwargs,
) -> None:
    """
    Handle SES bounce event.
    """
    ses_message_id = (mail_obj or {}).get("messageId", "")
    email = _get_generated_email(ses_message_id)
    if email is None:
        return

    # Set status to bounced and record bounce timestamp.
    bounce_timestamp = parse_datetime((bounce_obj or {}).get("timestamp", ""))
    GeneratedEmail.objects.filter(
        id=email.id,
        status=GeneratedEmail.Status.SENT,
    ).update(
        status=GeneratedEmail.Status.BOUNCED,
        bounced_at=bounce_timestamp,
    )


@receiver(complaint_received)
def handle_ses_complaint_event(
    sender: object,
    mail_obj: dict | None,
    complaint_obj: dict | None,
    **kwargs,
) -> None:
    """
    Handle SES complaint (spam report) event.
    """
    ses_message_id = (mail_obj or {}).get("messageId", "")
    email = _get_generated_email(ses_message_id)
    if email is None:
        return

    # Set status to complained and record complaint timestamp.
    complaint_timestamp = parse_datetime((complaint_obj or {}).get("timestamp", ""))
    GeneratedEmail.objects.filter(
        id=email.id,
        status=GeneratedEmail.Status.SENT,
    ).update(
        status=GeneratedEmail.Status.COMPLAINED,
        complained_at=complaint_timestamp,
    )


def _get_generated_email(ses_message_id: str) -> GeneratedEmail | None:
    """
    Look up a `GeneratedEmail` by SES MessageId.
    Returns `None` if not found or on lookup failure.
    """
    if not ses_message_id:
        return None
    try:
        return GeneratedEmail.objects.get(ses_message_id=ses_message_id)
    except GeneratedEmail.DoesNotExist:
        return None
    except GeneratedEmail.MultipleObjectsReturned:
        logger.error("Multiple GeneratedEmail for SES message ID=%s", ses_message_id)
        return None


@receiver(
    post_save, sender=ResearcherProfile, dispatch_uid="refresh_researcher_profile"
)
def on_researcher_profile_saved(sender, instance, raw, update_fields, **kwargs):
    """Invalidate the previous author's context in the selection transaction."""
    if raw or (
        update_fields is not None and "openalex_author_ids" not in update_fields
    ):
        return
    ResearcherProfileEnrichment.objects.update_or_create(
        researcher_profile=instance,
        defaults={"profile": {}, "refresh_at": timezone.now()},
    )
    # Beat also picks up due rows if the broker is unavailable at commit time.
    transaction.on_commit(
        partial(refresh_researcher_profile.delay, instance.pk), robust=True
    )
