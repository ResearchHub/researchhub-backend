import logging
from datetime import UTC, datetime, timedelta

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Exists, OuterRef, Q

from notification.models import Notification
from notification.services import NotificationService
from purchase.circle.service import CircleWalletService
from purchase.models import Fundraise, UsdFundraiseContribution
from purchase.services.donate_gg_service import DonateGgBusyError, DonateGgService
from purchase.services.funding_credits_reminder_service import (
    FundingCreditsReminderService,
)
from purchase.services.fundraise_service import FundraiseService
from purchase.services.grant_application_service import GrantApplicationService
from purchase.services.subscription_service import SubscriptionService
from reputation.models import Deposit
from researchhub.celery import (
    QUEUE_EXTERNAL_REPORTING,
    QUEUE_NOTIFICATION,
    QUEUE_PURCHASES,
    app,
)

logger = logging.getLogger(__name__)


@app.task(queue=QUEUE_EXTERNAL_REPORTING)
def sync_donate_gg_rfps():
    return DonateGgService().sync_batch()


@app.task(queue=QUEUE_EXTERNAL_REPORTING)
def refresh_donate_gg_rfp(post_id):
    return DonateGgService().sync_post(post_id)


# Five retries a minute apart; after that the hourly pass picks the RFP up.
@app.task(bind=True, queue=QUEUE_EXTERNAL_REPORTING, max_retries=5)
def refresh_donate_gg_rfp_after_webhook(self, post_id):
    try:
        return DonateGgService().sync_post(post_id, after_webhook=True)
    except DonateGgBusyError:
        if self.request.retries >= self.max_retries:
            logger.warning("Donate.gg busy; RFP %s left for the hourly pass", post_id)
            return 0
        raise self.retry(countdown=60)


@app.task(queue=QUEUE_PURCHASES)
def complete_eligible_fundraises():
    """
    Automatically complete fundraises that have met their goal and are a week old.
    This task checks for OPEN fundraises that:
    1. Have raised funds equal to or greater than their goal amount
    2. Are at least 7 days old (based on start_date)
    3. Have escrow funds or non-refunded USD contributions to payout
    """
    logger.info("Starting complete_eligible_fundraises task")

    # Calculate the cutoff date (7 days ago)
    cutoff_date = datetime.now(UTC) - timedelta(days=7)

    has_usd_contributions = Exists(
        UsdFundraiseContribution.objects.not_refunded().filter(fundraise=OuterRef("pk"))
    )

    # Get all open fundraises that are at least a week old
    eligible_fundraises = (
        Fundraise.objects.filter(
            status=Fundraise.OPEN,
            start_date__lte=cutoff_date,
            escrow__isnull=False,
        )
        .filter(Q(escrow__amount_holding__gt=0) | has_usd_contributions)
        .select_related("escrow")
    )

    fundraise_service = FundraiseService()
    completed_count = 0
    error_count = 0

    for fundraise in eligible_fundraises:
        try:
            if fundraise.has_met_goal():
                fundraise_service.complete_fundraise(fundraise)
                completed_count += 1
                logger.info("Successfully completed fundraise %s", fundraise.id)

        except Exception:
            logger.exception("Error processing fundraise %s", fundraise.id)
            error_count += 1

    logger.info("Completed %d fundraises, %d errors", completed_count, error_count)
    return {
        "completed_count": completed_count,
        "error_count": error_count,
        "processed_total": completed_count + error_count,
    }


@app.task(queue=QUEUE_NOTIFICATION)
def send_grant_application_owner_email(application_id: int) -> None:
    """Email the RFP owner the applicant's name and a link to the proposal."""
    GrantApplicationService().send_application_email(application_id)


@app.task(queue=QUEUE_NOTIFICATION)
def send_monthly_preregistration_update_reminders():
    now = datetime.now(UTC)

    # Get distinct (author, unified_document) pairs with completed fundraises.
    # We send at most one reminder per author per document per month.
    completed_fundraises = (
        Fundraise.objects.filter(status=Fundraise.COMPLETED)
        .select_related("created_by", "unified_document")
        .order_by("created_date")
    )

    fundraise_ct = ContentType.objects.get_for_model(Fundraise)
    notifications = NotificationService()
    sent_count = 0
    seen_pairs = set()

    for fundraise in completed_fundraises:
        pair = (fundraise.created_by_id, fundraise.unified_document_id)
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)

        already_sent = Notification.objects.filter(
            notification_type=Notification.PREREGISTRATION_UPDATE_REMINDER,
            recipient=fundraise.created_by,
            content_type=fundraise_ct,
            object_id__in=Fundraise.objects.filter(
                unified_document=fundraise.unified_document,
                created_by=fundraise.created_by,
                status=Fundraise.COMPLETED,
            ).values_list("id", flat=True),
            created_date__year=now.year,
            created_date__month=now.month,
        ).exists()

        if already_sent:
            continue

        try:
            notifications.send(
                Notification.PREREGISTRATION_UPDATE_REMINDER,
                recipient=fundraise.created_by,
                action_user=fundraise.created_by,
                item=fundraise,
                unified_document=fundraise.unified_document,
            )
            sent_count += 1
        except Exception:
            logger.exception(
                "Error sending preregistration update reminder for fundraise %s",
                fundraise.id,
            )

    logger.info("Sent %d preregistration update reminders", sent_count)

    return {"sent_count": sent_count}


@app.task(queue=QUEUE_NOTIFICATION)
def send_funding_credits_reminders() -> dict[str, int]:
    """Remind users who still hold unspent funding credits to spend them."""
    return FundingCreditsReminderService().send_reminders()


def dispatch_sweep(wallet, amount, network, circle_transaction_id):
    """Schedule the sweep task after the current DB transaction commits."""
    sweep_wallet_id = wallet.get_circle_wallet_id_for_network(network)
    if sweep_wallet_id:
        transaction.on_commit(
            lambda: sweep_deposit_to_multisig.delay(
                sweep_wallet_id, amount, network, circle_transaction_id
            )
        )
    else:
        logger.error(
            "No Circle wallet ID for network=%s wallet_pk=%s "
            "circle_transaction_id=%s — skipping sweep",
            network,
            wallet.pk,
            circle_transaction_id,
        )


@app.task(
    bind=True,
    queue=QUEUE_PURCHASES,
    max_retries=3,
    default_retry_delay=60,
)
def sweep_deposit_to_multisig(self, circle_wallet_id, amount, network, sweep_reference):
    """
    Celery wrapper for CircleWalletService.execute_sweep.

    Handles retry logic; business logic lives in the service.
    """
    try:
        service = CircleWalletService()
        service.execute_sweep(
            circle_wallet_id=circle_wallet_id,
            amount=amount,
            network=network,
            sweep_reference=sweep_reference,
        )
    except Exception as exc:
        deposit = Deposit.objects.filter(circle_transaction_id=sweep_reference).first()
        if deposit and self.request.retries >= self.max_retries:
            deposit.sweep_status = Deposit.SWEEP_FAILED
            deposit.save(update_fields=["sweep_status"])
        raise self.retry(exc=exc)


@app.task(
    queue=QUEUE_PURCHASES,
    autoretry_for=(Exception,),
    # Goes on for longer than a checkout can hold the account's lock.
    retry_backoff=20,
    retry_jitter=False,
    max_retries=5,
)
def cancel_user_subscriptions(user_id: int) -> None:
    """End a deleted account's subscriptions."""
    SubscriptionService().cancel_for_user(user_id)


@app.task(queue=QUEUE_PURCHASES)
def stop_unwanted_renewals() -> None:
    """Stop charging accounts that were suspended or deleted."""
    SubscriptionService().stop_unwanted_renewals()
