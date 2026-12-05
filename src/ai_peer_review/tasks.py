import logging
from datetime import timedelta

from django.utils import timezone

from ai_peer_review.constants import AI_RECHECK_PENDING_STALE_SECONDS
from ai_peer_review.models import (
    ProposalKeyInsight,
    ProposalReview,
    RecheckStatus,
    Status,
)
from ai_peer_review.services.auto_run_guards import (
    KEY_INSIGHTS,
    REVIEW,
    SKIP_DAILY_LIMIT,
    SKIP_EDITOR_STARTED,
    SKIP_UNCHANGED,
    WEAKNESS_RECHECK,
    AutoRunGuardsService,
)
from ai_peer_review.services.key_insight_check_summary_service import (
    SWEEP_BATCH,
    KeyInsightCheckSummaryService,
    checks_waiting_for_summary,
)
from ai_peer_review.services.proposal_key_insights_service import (
    ProposalKeyInsightsService,
)
from ai_peer_review.services.proposal_review_service import (
    flag_proposal_edited,
    reset_proposal_review_for_rerun,
    run_proposal_review,
)
from ai_peer_review.services.rfp_summary_service import run_rfp_summary
from ai_peer_review.services.weakness_recheck_service import WeaknessRecheckService
from purchase.models import GrantApplication
from researchhub.celery import app
from researchhub_document.models import ResearchhubPost
from researchhub_document.related_models.constants.document_type import PREREGISTRATION

logger = logging.getLogger(__name__)

FOLLOW_UP_DELAY_SECONDS = 60


@app.task
def process_proposal_review_task(review_id: int):

    run_proposal_review(review_id)


@app.task
def process_rfp_summary_task(rfp_summary_id: int):

    run_rfp_summary(rfp_summary_id)


def schedule_proposal_reviews_after_save(post_id: int) -> None:
    """
    Run the AI review a delay after this proposal save. A newer save replaces
    this one, so only the last save in a row of edits runs.
    """
    token = AutoRunGuardsService.new_token(REVIEW, post_id)
    review_ids = list(
        ProposalReview.objects.filter(
            unified_document__posts__id=post_id, grant__isnull=False
        ).values_list("id", flat=True)
    )
    AutoRunGuardsService.set_recheck_status(review_ids, RecheckStatus.PENDING)
    auto_run_proposal_reviews_for_post.apply_async(
        args=[post_id],
        kwargs={"force": False, "token": token},
        countdown=AutoRunGuardsService.delay_seconds(REVIEW),
    )


@app.task
def auto_run_proposal_reviews_for_post(
    post_id: int, force: bool = False, token: str | None = None
) -> None:
    """
    For a proposal (preregistration) post, enqueue a guarded AI proposal review per
    linked grant. With a ``token`` from a save, a newer save drops this run.
    """
    if token and not AutoRunGuardsService.is_latest_token(REVIEW, post_id, token):
        logger.info("auto_run_proposal_reviews_for_post: newer save for %s", post_id)
        return

    try:
        post = ResearchhubPost.objects.select_related("unified_document").get(
            pk=post_id
        )
    except ResearchhubPost.DoesNotExist:
        logger.warning("auto_run_proposal_reviews_for_post: post %s not found", post_id)
        return

    if post.document_type != PREREGISTRATION:
        return

    applications = GrantApplication.objects.filter(
        preregistration_post_id=post_id
    ).select_related("grant")
    for application in applications:
        review, _created = ProposalReview.objects.get_or_create(
            unified_document=post.unified_document,
            grant=application.grant,
            defaults={
                "status": Status.PENDING,
            },
        )

        guarded_run_proposal_review.delay(review.id, force)


@app.task
def auto_run_proposal_review_for_grant_application(
    grant_application_id: int, force: bool = False
) -> None:
    """
    Enqueue a single guarded AI proposal review for one (post, grant) pair.
    """
    try:
        application = GrantApplication.objects.select_related(
            "grant",
            "preregistration_post",
            "preregistration_post__unified_document",
        ).get(pk=grant_application_id)
    except GrantApplication.DoesNotExist:
        logger.warning(
            "auto_run_proposal_review_for_grant_application: "
            "GrantApplication %s not found",
            grant_application_id,
        )
        return

    post = application.preregistration_post
    if post.document_type != PREREGISTRATION:
        return

    review, _created = ProposalReview.objects.get_or_create(
        unified_document=post.unified_document,
        grant=application.grant,
        defaults={
            "status": Status.PENDING,
        },
    )

    guarded_run_proposal_review.delay(review.id, force)


def schedule_key_insights_for_ud(unified_document_id: int) -> None:
    """
    Run key insights a short delay after an AI review or an award. Several
    triggers in a row give one run.
    """
    token = AutoRunGuardsService.new_token(KEY_INSIGHTS, unified_document_id)
    review_ids = list(
        ProposalReview.objects.filter(
            unified_document_id=unified_document_id, status=Status.COMPLETED
        ).values_list("id", flat=True)
    )
    AutoRunGuardsService.set_recheck_status(review_ids, RecheckStatus.PENDING)
    auto_run_proposal_key_insights_for_ud.apply_async(
        args=[unified_document_id],
        kwargs={"force": True, "token": token},
        countdown=AutoRunGuardsService.delay_seconds(KEY_INSIGHTS),
    )


@app.task
def auto_run_proposal_key_insights_for_ud(
    unified_document_id: int, force: bool = False, token: str | None = None
) -> None:
    """
    Enqueue guarded key-insights runs for every completed proposal review on this
    document. With a ``token``, a newer trigger drops this run.
    """
    if token and not AutoRunGuardsService.is_latest_token(
        KEY_INSIGHTS, unified_document_id, token
    ):
        logger.info(
            "auto_run_proposal_key_insights_for_ud: newer trigger for %s",
            unified_document_id,
        )
        return

    reviews = ProposalReview.objects.filter(
        unified_document_id=unified_document_id,
        status=Status.COMPLETED,
    ).values_list("id", flat=True)
    for rid in reviews:
        guarded_run_proposal_key_insights.delay(rid, force)


@app.task
def guarded_run_proposal_review(review_id: int, force: bool = False) -> None:
    try:
        review = ProposalReview.objects.select_related("unified_document", "grant").get(
            pk=review_id
        )
    except ProposalReview.DoesNotExist:
        logger.warning("guarded_run_proposal_review: review %s not found", review_id)
        return

    if not AutoRunGuardsService.acquire_run_lock(REVIEW, review_id):
        logger.info("guarded_run_proposal_review: running, follow-up %s", review_id)
        return

    try:
        skip, reason = AutoRunGuardsService.should_skip_proposal_review(
            review, force=force
        )
        if skip:
            logger.warning(
                "guarded_run_proposal_review: skip review=%s reason=%s",
                review_id,
                reason,
            )
            if reason == SKIP_UNCHANGED:
                AutoRunGuardsService.set_recheck_status([review_id], RecheckStatus.DONE)
            elif reason == SKIP_EDITOR_STARTED:
                flag_proposal_edited(review)
                # The list stays; fixed weaknesses are retired (plan 9.5).
                recheck_weaknesses_after_update.delay(review_id)
            elif reason == SKIP_DAILY_LIMIT:
                AutoRunGuardsService.set_recheck_status(
                    [review_id], RecheckStatus.SKIPPED_LIMIT
                )
            return

        reset_proposal_review_for_rerun(review)
        try:
            run_proposal_review(review_id)
        except Exception:
            logger.exception("guarded_run_proposal_review failed review=%s", review_id)
        review.refresh_from_db(fields=["status"])
        if review.status == Status.FAILED:
            AutoRunGuardsService.set_recheck_status([review_id], RecheckStatus.FAILED)
    finally:
        if AutoRunGuardsService.release_run_lock(REVIEW, review_id):
            guarded_run_proposal_review.apply_async(
                args=[review_id, force], countdown=FOLLOW_UP_DELAY_SECONDS
            )


@app.task
def recheck_weaknesses_after_update(review_id: int) -> None:
    """
    After a proposal update, once an editor has started: one AI call checks
    which listed weaknesses the update fixes. One run per review at a time; a
    save during a run asks for one follow-up.
    """
    if not AutoRunGuardsService.acquire_run_lock(WEAKNESS_RECHECK, review_id):
        logger.info("recheck_weaknesses_after_update: follow-up %s", review_id)
        return
    try:
        WeaknessRecheckService().run(review_id)
    except ProposalReview.DoesNotExist:
        logger.warning("recheck_weaknesses_after_update: no review %s", review_id)
    finally:
        if AutoRunGuardsService.release_run_lock(WEAKNESS_RECHECK, review_id):
            recheck_weaknesses_after_update.apply_async(
                args=[review_id], countdown=FOLLOW_UP_DELAY_SECONDS
            )


@app.task
def guarded_run_proposal_key_insights(review_id: int, force: bool = False) -> None:
    try:
        review = ProposalReview.objects.select_related("unified_document", "grant").get(
            pk=review_id
        )
    except ProposalReview.DoesNotExist:
        logger.warning(
            "guarded_run_proposal_key_insights: review %s not found", review_id
        )
        return

    if not AutoRunGuardsService.acquire_run_lock(KEY_INSIGHTS, review_id):
        logger.info(
            "guarded_run_proposal_key_insights: running, follow-up %s", review_id
        )
        return

    try:
        skip, reason = AutoRunGuardsService.should_skip_key_insights(
            review, force=force
        )
        if skip:
            logger.warning(
                "guarded_run_proposal_key_insights: skip review=%s reason=%s",
                review_id,
                reason,
            )
            if reason == SKIP_DAILY_LIMIT:
                AutoRunGuardsService.set_recheck_status(
                    [review_id], RecheckStatus.SKIPPED_LIMIT
                )
            return

        try:
            ProposalKeyInsightsService().run(review_id, force=force)
        except Exception:
            logger.exception(
                "guarded_run_proposal_key_insights failed review=%s", review_id
            )
            AutoRunGuardsService.set_recheck_status([review_id], RecheckStatus.FAILED)
    finally:
        if AutoRunGuardsService.release_run_lock(KEY_INSIGHTS, review_id):
            guarded_run_proposal_key_insights.apply_async(
                args=[review_id, force], countdown=FOLLOW_UP_DELAY_SECONDS
            )


@app.task
def retry_skipped_ai_runs() -> None:
    """
    Twice a day (just after midnight UTC, when the caps reset, and just after
    midday): re-run what a cap skipped, what a stopped worker left stuck in
    "processing", rechecks still "pending" long after their run should
    have happened (the scheduled task was lost), and completed reviews that
    never got key insights. Every run goes through the
    normal guards and caps, so the midday pass cannot exceed a cap.
    """
    stale_before = AutoRunGuardsService.stale_before()
    review_ids = set(
        ProposalKeyInsight.objects.filter(
            recheck_status=RecheckStatus.SKIPPED_LIMIT
        ).values_list("proposal_review_id", flat=True)
    )
    review_ids |= set(
        ProposalKeyInsight.objects.filter(
            status=Status.PROCESSING, updated_date__lt=stale_before
        ).values_list("proposal_review_id", flat=True)
    )
    review_ids |= set(
        ProposalKeyInsight.objects.filter(
            recheck_status=RecheckStatus.PENDING,
            updated_date__lt=timezone.now()
            - timedelta(seconds=AI_RECHECK_PENDING_STALE_SECONDS),
        ).values_list("proposal_review_id", flat=True)
    )
    review_ids |= set(
        ProposalReview.objects.filter(
            grant__isnull=False,
            status__in=(Status.PENDING, Status.PROCESSING),
            updated_date__lt=stale_before,
        ).values_list("id", flat=True)
    )
    # A completed review without key insights has no row to hold a
    # ``skipped_limit`` mark, so a capped run on it would never be retried.
    # Only reviews with a text hash (finished since the hash was added):
    # older ones have none, so every one would re-run the full AI review.
    review_ids |= set(
        ProposalReview.objects.filter(
            grant__isnull=False,
            status=Status.COMPLETED,
            key_insight__isnull=True,
            updated_date__lt=stale_before,
        )
        .exclude(last_input_hash="")
        .values_list("id", flat=True)
    )

    reviews = ProposalReview.objects.select_related("unified_document").filter(
        id__in=review_ids
    )
    for review in reviews:
        if review.status == Status.COMPLETED and AutoRunGuardsService.is_unchanged(
            review
        ):
            guarded_run_proposal_key_insights.delay(review.id, True)
        else:
            guarded_run_proposal_review.delay(review.id, False)
    if review_ids:
        logger.info("retry_skipped_ai_runs: %s proposal reviews", len(review_ids))


class AnswerSummaryError(Exception):
    """Some answers got no summary; the task retries them."""


@app.task(
    bind=True,
    autoretry_for=(AnswerSummaryError,),
    max_retries=3,
    retry_backoff=60,
)
def summarize_awarded_answers(self, bounty_id: int) -> None:
    """After an award, a short AI summary of each awarded answer."""
    checks = checks_waiting_for_summary(bounty_id)
    _written, failed = KeyInsightCheckSummaryService().summarize(checks)
    if failed:
        raise AnswerSummaryError(f"{failed} answers on bounty {bounty_id}")


@app.task
def summarize_missing_answer_summaries() -> None:
    """Daily: answers on awarded reviews still without a summary."""
    checks = checks_waiting_for_summary()[:SWEEP_BATCH]
    written, failed = KeyInsightCheckSummaryService().summarize(checks)
    if written or failed:
        logger.info("Answer summary sweep: %s written, %s failed", written, failed)


@app.task(
    bind=True,
    autoretry_for=(AnswerSummaryError,),
    max_retries=3,
    retry_backoff=60,
)
def summarize_decided_answers(self, review_id: int) -> None:
    """After points are decided on a tip, summarize the tipped answers."""
    checks = checks_waiting_for_summary(review_id=review_id)
    _written, failed = KeyInsightCheckSummaryService().summarize(checks)
    if failed:
        raise AnswerSummaryError(f"{failed} answers on review {review_id}")
