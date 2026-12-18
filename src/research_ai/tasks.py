import contextlib
import logging
from functools import partial

from django.utils import timezone

from research_ai.constants import VALID_EMAIL_TEMPLATE_KEYS
from research_ai.models import (
    ExpertSearch,
    GeneratedEmail,
    ProposalDraft,
    ResearcherProfileEnrichment,
)
from research_ai.services.agent_files import AgentFileService
from research_ai.services.content_screening_service import ContentScreeningService
from research_ai.services.cover_image_service import CoverImageService
from research_ai.services.expert_finder import finder as expert_finder_mod
from research_ai.services.expert_finder.display import ExpertDisplay
from research_ai.services.expert_finder.persist import ExpertPersist
from research_ai.services.jev_client import DecisionError
from research_ai.services.notebook_chat import NotebookChatService
from research_ai.services.outreach.email_generator import generate_expert_email
from research_ai.services.outreach.email_sender import send_outreach_email
from research_ai.services.outreach.invited_experts import (
    grant_invited_expert_access_for_send,
    link_experts_for_new_user,
)
from research_ai.services.outreach.proposal_draft_outreach import (
    build_proposal_draft_prompt_context,
)
from research_ai.services.outreach.rfp_email_context import (
    get_expert_for_search_by_email,
)
from research_ai.services.proposal_draft import run_proposal_draft
from research_ai.services.proposal_draft.cancel_service import ACTIVE_STATUSES
from research_ai.services.proposal_draft.liveness_service import (
    ProposalDraftLivenessService,
)
from research_ai.services.prospect_signals.account_lookup import (
    ProspectAccountLookupService,
)
from research_ai.services.prospect_signals.config import (
    RUN_SECONDS as PROSPECT_SIGNALS_RUN_SECONDS,
)
from research_ai.services.prospect_signals.run_service import ProspectRunService
from research_ai.services.recruiting_chat.contact_service import (
    RecruitingContactService,
)
from research_ai.services.recruiting_chat.refill_job import (
    RecruitingRefillJobService,
)
from research_ai.services.researcher_profile.enrichment_service import EnrichmentService
from research_ai.services.social_share_service import (
    GENERATION_TIME_LIMIT_SECONDS,
    SocialShareService,
)
from research_ai.services.transcription_service import (
    TIME_LIMIT_SECONDS as TRANSCRIPTION_TIME_LIMIT_SECONDS,
)
from research_ai.services.transcription_service import TranscriptionService
from research_ai.services.usage_budget import ReservationHeartbeat
from research_ai.services.usage_budget.reservation import reservation_deadline
from researchhub.celery import QUEUE_AGENTS, app
from researchhub_comment.models import RhCommentModel
from user.models import User

logger = logging.getLogger(__name__)

# Ceilings against a runaway live worker, not liveness: a killed task's run is
# reclaimed by ``reclaim_lost_agent_runs`` once its lease lapses.
NOTEBOOK_CHAT_TURN_TIME_LIMIT = 2 * 60 * 60
PROPOSAL_DRAFT_TIME_LIMIT = 4 * 60 * 60
HARD_TIME_LIMIT_GRACE = 5 * 60
# A lost file task is failed by the first status read past its timeout.
AGENT_FILE_PROCESSING_TIME_LIMIT = 5 * 60
# One lookup bounds itself to about two minutes; this is the backstop.
RECRUITING_EMAIL_LOOKUP_TIME_LIMIT = 5 * 60
# Likewise: a refill bounds itself to a minute from when it was asked for.
RECRUITING_REFILL_TIME_LIMIT = 2 * 60


@app.task(queue=QUEUE_AGENTS, time_limit=15 * 60)
def refresh_researcher_profile(pk: int):
    EnrichmentService().refresh(pk)


@app.task(queue=QUEUE_AGENTS)
def refresh_due_researcher_profiles():
    due = ResearcherProfileEnrichment.objects.filter(
        refresh_at__lte=timezone.now()
    ).order_by("refresh_at")
    for pk in due.values_list("pk", flat=True)[:100]:
        refresh_researcher_profile.delay(pk)


def _update_search_progress(
    search_id: str,
    percent: int,
    message: str,
    status: str = ExpertSearch.Status.PROCESSING,
):
    """Update ExpertSearch progress in DB (for use from Celery)."""

    try:
        ExpertSearch.objects.filter(id=int(search_id)).update(
            progress=percent,
            current_step=message[:512],
            status=status,
        )
    except Exception as e:
        logger.warning("Failed to update expert search progress: %s", e)


def _expert_search_task_progress_callback(
    task_self, sid: str, percent: int, message: str
):
    """Update DB and Celery meta for expert search progress."""
    status = (
        ExpertSearch.Status.COMPLETED
        if percent == 100
        else ExpertSearch.Status.PROCESSING
    )
    _update_search_progress(sid, percent, message, status=status)
    with contextlib.suppress(Exception):
        task_self.update_state(
            state="PROGRESS", meta={"progress": percent, "status": message}
        )


def _resolve_expert_finder_task_inputs(
    search_id: str,
    additional_context: str | None,
) -> tuple[ExpertSearch | None, str | None]:
    """
    Load ExpertSearch and resolve additional_context.

    Returns ``(None, None)`` when the search row is missing.
    """
    try:
        es = ExpertSearch.objects.get(id=int(search_id))
    except ExpertSearch.DoesNotExist:
        logger.warning("run_expert_finder_search: ExpertSearch %s not found", search_id)
        return None, None

    if additional_context is not None:
        ctx: str | None = additional_context
    else:
        stripped = (es.additional_context or "").strip()
        ctx = stripped or None

    return es, ctx


def _finalize_expert_search_in_db(
    search_id: str,
    result: dict,
    end_time,
    processing_time: float,
) -> bool:
    """
    Persist result to ExpertSearch. Returns True if the run failed (soft failure).
    """
    sid = int(search_id)
    if result.get("status") == ExpertSearch.Status.FAILED:
        error_message = (result.get("error_message") or "")[:10000]
        ExpertSearch.objects.filter(id=sid).update(
            status=ExpertSearch.Status.FAILED,
            progress=0,
            current_step=(result.get("current_step") or "Expert search failed")[:512],
            expert_count=0,
            report_pdf_url="",
            report_csv_url="",
            processing_time=processing_time,
            completed_at=end_time,
            llm_model=result.get("llm_model", ""),
            error_message=error_message,
        )
        snippet = error_message[:200] if len(error_message) > 200 else error_message
        current_step = (result.get("current_step") or "Expert search failed")[:512]
        logger.warning(
            "Expert finder failed for search_id=%s step=%s: %s",
            search_id,
            current_step,
            snippet,
        )
        return True

    ExpertSearch.objects.filter(id=sid).update(
        status=ExpertSearch.Status.COMPLETED,
        progress=100,
        current_step="Expert search completed!",
        expert_count=result.get("expert_count", 0),
        report_pdf_url=result.get("report_urls", {}).get("pdf", ""),
        report_csv_url=result.get("report_urls", {}).get("csv", ""),
        processing_time=processing_time,
        completed_at=end_time,
        llm_model=result.get("llm_model", ""),
    )
    return False


@app.task
def link_experts_after_signup(
    normalized_email: str,
    user_id: int,
) -> None:
    """
    For a newly created user: link ``Expert`` rows (``registered_user``) when outreach
    qualifies.
    """
    try:
        user = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        logger.warning(
            "link_experts_after_signup: user_id=%s not found",
            user_id,
        )
        return
    link_experts_for_new_user(
        normalized_email=normalized_email,
        user=user,
    )


@app.task(bind=True)
def run_expert_finder_search(
    self,
    search_id: str,
    query: str,
    config: dict,
    *,
    is_pdf: bool = False,
    additional_context: str | None = None,
):
    """
    Background task to process an expert search.

    Args:
        search_id: ExpertSearch id (string of integer).
        query: Research description or document text.
        config: Dict with expert_count, expertise_level, region, state, gender.
        is_pdf: True if query was extracted from PDF.
        additional_context: Optional user notes to steer the model alongside query.
    """

    progress_callback = partial(_expert_search_task_progress_callback, self)

    es, additional_context = _resolve_expert_finder_task_inputs(
        search_id, additional_context
    )
    if es is None:
        return {"status": "not_found", "search_id": search_id}

    try:
        logger.info("Starting expert finder for search_id=%s", search_id)
        _update_search_progress(
            search_id,
            5,
            "Initializing expert search...",
            status=ExpertSearch.Status.PROCESSING,
        )
        start_time = timezone.now()
        result = expert_finder_mod.run_expert_finder_search(
            search_id=search_id,
            query=query,
            config=config,
            is_pdf=is_pdf,
            additional_context=additional_context,
            progress_callback=progress_callback,
        )
        end_time = timezone.now()
        processing_time = (end_time - start_time).total_seconds()
        failed = _finalize_expert_search_in_db(
            search_id, result, end_time, processing_time
        )
        if failed:
            return result
        logger.info(
            "Expert finder completed search_id=%s experts=%s time=%.2fs",
            search_id,
            result.get("expert_count", 0),
            processing_time,
        )
        return result
    except Exception as e:
        logger.exception(
            "Expert finder search task failed", extra={"search_id": search_id}
        )
        err = str(e)[:10000]
        _update_search_progress(
            search_id,
            0,
            f"Processing failed: {err}",
            status=ExpertSearch.Status.FAILED,
        )
        ExpertSearch.objects.filter(id=int(search_id)).update(
            status=ExpertSearch.Status.FAILED,
            error_message=err,
        )
        raise


@app.task(
    queue=QUEUE_AGENTS,
    soft_time_limit=NOTEBOOK_CHAT_TURN_TIME_LIMIT,
    time_limit=NOTEBOOK_CHAT_TURN_TIME_LIMIT + HARD_TIME_LIMIT_GRACE,
)
def run_notebook_chat_turn_task(execution_id: int):
    """
    Background task to run one prepared notebook chat turn.
    """
    logger.info("Starting notebook chat turn", extra={"execution_id": execution_id})
    result = NotebookChatService().run_turn(execution_id)
    if result.get("error"):
        logger.warning(
            "Notebook chat turn ended with an error",
            extra={"execution_id": execution_id, "error": result["error"]},
        )
    return result


@app.task(
    queue=QUEUE_AGENTS,
    soft_time_limit=RECRUITING_EMAIL_LOOKUP_TIME_LIMIT,
    time_limit=RECRUITING_EMAIL_LOOKUP_TIME_LIMIT + HARD_TIME_LIMIT_GRACE,
)
def find_recruiting_email_task(entry_id: int):
    """
    Look up the email address of one person on a recruiting list.
    """
    return {
        "entry_id": entry_id,
        "status": RecruitingContactService().run_lookup(entry_id),
    }


@app.task(
    queue=QUEUE_AGENTS,
    soft_time_limit=RECRUITING_REFILL_TIME_LIMIT,
    time_limit=RECRUITING_REFILL_TIME_LIMIT + HARD_TIME_LIMIT_GRACE,
)
def refill_recruiting_list_task(job_id: int):
    """
    Refill a recruiting list after a filter change.
    """
    return {"job_id": job_id, "status": RecruitingRefillJobService().run(job_id)}


@app.task(
    queue=QUEUE_AGENTS,
    soft_time_limit=PROSPECT_SIGNALS_RUN_SECONDS,
    time_limit=PROSPECT_SIGNALS_RUN_SECONDS + HARD_TIME_LIMIT_GRACE,
)
def run_prospect_signals_task(
    include_grok: bool = False, trigger: str = "schedule", run_id: int | None = None
):
    """
    Look for people on X who say they want research done. Beat starts
    scheduled runs (``trigger`` "schedule"), which do nothing outside
    production; a manual run is started by the API and passed as ``run_id``.
    """
    service = ProspectRunService()
    if run_id is not None:
        return {"run_id": run_id, "status": service.run(run_id)}
    if trigger != "schedule":
        raise ValueError(f"a {trigger} run needs a run_id")
    return {"status": service.run_scheduled(include_grok=include_grok)}


@app.task(queue=QUEUE_AGENTS)
def look_up_prospect_accounts_task():
    """
    Look up on X the watchlist accounts a moderator added. Queued on the
    agents queue, whose worker holds the X token.
    """
    return {"settled": ProspectAccountLookupService().look_up_unchecked()}


@app.task(queue=QUEUE_AGENTS)
def reclaim_lost_agent_runs():
    """
    Fail queued or running Research AI jobs whose worker stopped heartbeating.
    """
    executions = NotebookChatService().reclaim_lost_turns()
    drafts = ProposalDraftLivenessService().reclaim_lost()
    return {
        "executions": [execution.id for execution in executions],
        "proposal_drafts": [draft.id for draft in drafts],
    }


@app.task(
    queue=QUEUE_AGENTS,
    soft_time_limit=AGENT_FILE_PROCESSING_TIME_LIMIT,
    time_limit=AGENT_FILE_PROCESSING_TIME_LIMIT + HARD_TIME_LIMIT_GRACE,
)
def process_agent_file_task(file_id: int):
    """
    Extract the text of one uploaded chat file.
    """
    return {"file_id": file_id, "status": AgentFileService().process(file_id)}


@app.task(
    queue=QUEUE_AGENTS,
    soft_time_limit=CoverImageService.TIME_LIMIT_SECONDS,
    time_limit=CoverImageService.TIME_LIMIT_SECONDS + HARD_TIME_LIMIT_GRACE,
)
def generate_cover_image_task(generation_id: int):
    """
    Generate the cover image of one proposal or RFP request.
    """
    CoverImageService().run(generation_id)


@app.task(queue=QUEUE_AGENTS)
def purge_agent_files():
    """
    Delete chat files never sent and files of removed conversations.
    """
    return {"purged": AgentFileService().purge()}


@app.task(
    queue=QUEUE_AGENTS,
    soft_time_limit=PROPOSAL_DRAFT_TIME_LIMIT,
    time_limit=PROPOSAL_DRAFT_TIME_LIMIT + HARD_TIME_LIMIT_GRACE,
)
def run_proposal_draft_task(draft_id: int):
    """
    Background task to run one headless proposal-drafting job.
    """
    try:
        draft = ProposalDraft.objects.get(id=draft_id)
    except ProposalDraft.DoesNotExist:
        logger.warning("Proposal draft not found", extra={"draft_id": draft_id})
        return {"status": "not_found", "draft_id": draft_id}

    claimed = ProposalDraft.objects.filter(
        id=draft_id,
        status=ProposalDraft.Status.PENDING,
    ).update(
        status=ProposalDraft.Status.PROCESSING,
        usage_reservation_expires_at=reservation_deadline(),
    )
    if not claimed:
        draft.refresh_from_db(fields=["status"])
        logger.info(
            "Proposal draft task skipped because the job was already claimed",
            extra={"draft_id": draft_id, "status": draft.status},
        )
        return {
            "status": draft.status,
            "draft_id": draft_id,
            "skipped": "already_claimed",
        }

    # The claim above set the lease the heartbeat renews; load it.
    draft.refresh_from_db()
    logger.info("Starting proposal draft", extra={"draft_id": draft_id})
    start_time = timezone.now()
    try:
        generation_options = {
            key: draft.run_config[key]
            for key in ("effort", "thinking", "temperature")
            if key in draft.run_config
        }
        with ReservationHeartbeat((draft,)) as heartbeat:
            result = run_proposal_draft(
                draft.search_expert_id,
                draft_id=draft.id,
                model_ref=draft.model_ref or None,
                heartbeat=heartbeat,
                **generation_options,
            )
    except Exception as e:
        logger.exception("Proposal draft task failed", extra={"draft_id": draft_id})
        # Conditional on the draft still being active, like every write the
        # runner makes. This is the last-resort handler for something that
        # escaped the runner entirely -- constructing it, or persisting its own
        # outcome -- and an unguarded write here would report a cancelled draft
        # as FAILED and stamp an error message on a deliberate stop.
        ProposalDraft.objects.filter(id=draft_id, status__in=ACTIVE_STATUSES).update(
            status=ProposalDraft.Status.FAILED,
            error_message=str(e)[:10000],
        )
        # The worker is exiting even if a concurrent cancellation won the
        # lifecycle update above, so its separate usage reservation can now go.
        ProposalDraft.objects.filter(id=draft_id).update(
            usage_reservation_expires_at=None
        )
        raise
    processing_time = (timezone.now() - start_time).total_seconds()
    ProposalDraft.objects.filter(id=draft_id).update(processing_time=processing_time)
    logger.info(
        "Proposal draft finished",
        extra={
            "draft_id": draft_id,
            "status": result.get("status"),
            "processing_time": processing_time,
        },
    )
    return result


def _normalize_template_for_bulk(template: str | None) -> tuple[str | None, str | None]:
    """Normalize stored GeneratedEmail.template to (template_key, custom_use_case)."""
    if template is None:
        return None, None
    template = template.strip()
    if not template:
        return "custom", None
    if template.startswith("custom:"):
        return "custom", template[7:].strip() or None
    if template in VALID_EMAIL_TEMPLATE_KEYS:
        return template, None
    return "custom", template or None


def _get_bulk_emails_task_context(
    generated_email_ids: list[int],
    template_id: int | None,
    created_by_id: int | None,
) -> tuple | None:
    """
    Resolve user and template params from the first processing placeholder.
    Returns (user, template_key, custom_use_case) or None if no placeholder found.
    """
    first = (
        GeneratedEmail.objects.filter(
            id__in=generated_email_ids,
            status=GeneratedEmail.Status.PROCESSING,
        )
        .select_related("expert_search", "created_by")
        .first()
    )
    if not first:
        return None
    user = first.created_by
    if template_id and created_by_id:
        with contextlib.suppress(User.DoesNotExist):
            user = User.objects.get(id=created_by_id)
    template_key, custom_use_case = _normalize_template_for_bulk(first.template)
    return (user, template_key, custom_use_case)


def _resolved_expert_dict_for_bulk(rec: GeneratedEmail) -> dict:
    """
    Prefer live ``Expert`` on the search; fall back to denormalized ``GeneratedEmail``.
    """
    es = rec.expert_search
    if es and rec.expert_email:
        expert = get_expert_for_search_by_email(es, rec.expert_email)
        if expert is not None:
            return ExpertDisplay.email_generation_dict(expert)
    return {
        "name": rec.expert_name or "",
        "title": rec.expert_title or "",
        "affiliation": rec.expert_affiliation or "",
        "expertise": rec.expertise or "",
        "email": (rec.expert_email or "").strip(),
        "notes": "",
    }


def _process_one_bulk_email(
    email_id: int,
    template_key: str | None,
    custom_use_case: str | None,
    user,
    template_id: int | None,
) -> tuple[int, int]:
    """
    Generate email for one placeholder and update record.
    Returns (success_delta, failed_delta).
    """
    rec = (
        GeneratedEmail.objects.filter(
            id=email_id,
            status=GeneratedEmail.Status.PROCESSING,
        )
        .select_related(
            "expert_search",
            "proposal_draft__note__latest_version",
            "proposal_draft__search_expert__expert_search__unified_document",
            "note_invitation",
        )
        .first()
    )
    if not rec:
        return 0, 0
    try:
        resolved_expert = _resolved_expert_dict_for_bulk(rec)
        proposal_draft_context = None
        if rec.proposal_draft_id and not rec.note_invitation_id:
            raise ValueError("Proposal outreach invitation is missing.")
        if rec.proposal_draft_id:
            proposal_draft_context = build_proposal_draft_prompt_context(
                draft=rec.proposal_draft,
                invitation=rec.note_invitation,
            )
        subject, body = generate_expert_email(
            resolved_expert=resolved_expert,
            template=template_key,
            custom_use_case=custom_use_case,
            expert_search=rec.expert_search,
            template_id=template_id,
            user=user,
            proposal_draft_context=proposal_draft_context,
        )
        rec.email_subject = subject
        rec.email_body = body
        rec.status = GeneratedEmail.Status.DRAFT
        rec.save(
            update_fields=[
                "email_subject",
                "email_body",
                "status",
                "updated_date",
            ]
        )
        return 1, 0
    except Exception as e:
        logger.warning("Bulk generate failed for email id=%s: %s", email_id, e)
        try:
            rec.status = GeneratedEmail.Status.FAILED
            rec.save(update_fields=["status", "updated_date"])
        except Exception:
            GeneratedEmail.objects.filter(id=email_id).update(
                status=GeneratedEmail.Status.FAILED
            )
        return 0, 1


def _mark_generated_emails_failed(email_ids: list[int]) -> None:
    """Set all given GeneratedEmail rows to FAILED; swallow per-id errors."""
    for email_id in email_ids:
        with contextlib.suppress(Exception):
            GeneratedEmail.objects.filter(id=email_id).update(
                status=GeneratedEmail.Status.FAILED
            )


@app.task(bind=True)
def process_bulk_generate_emails_task(
    self,
    generated_email_ids: list[int],
    *,
    template_id: int | None = None,
    created_by_id: int | None = None,
):
    """
    Process placeholder GeneratedEmail rows: generate subject/body and set status to
    draft.
    Placeholders have status=processing; on success set to draft, on failure set to
    failed.
    """
    if not generated_email_ids:
        return {"processed": 0}

    try:
        context = _get_bulk_emails_task_context(
            generated_email_ids, template_id, created_by_id
        )
        if context is None:
            logger.warning(
                "No processing placeholders found for ids=%s", generated_email_ids
            )
            return {"processed": 0}

        user, template_key, custom_use_case = context
        success = 0
        failed = 0
        for email_id in generated_email_ids:
            s, f = _process_one_bulk_email(
                email_id, template_key, custom_use_case, user, template_id
            )
            success += s
            failed += f
        return {"processed": success + failed, "success": success, "failed": failed}
    except Exception:
        logger.exception("Bulk generate task failed")
        _mark_generated_emails_failed(generated_email_ids)
        raise


@app.task(bind=True)
def send_queued_emails_task(
    self,
    generated_email_ids: list[int],
    reply_to: list[str] | None = None,
    cc: list[str] | None = None,
    from_email: str | None = None,
):
    """
    Send generated emails that are in SENDING status. Updates each to SENT on
    success or SEND_FAILED on failure.
    """

    cc_list = list(cc or [])
    reply_to_list = list(reply_to or [])
    qs = GeneratedEmail.objects.filter(
        id__in=generated_email_ids,
        status=GeneratedEmail.Status.SENDING,
    ).order_by("id")
    sent = 0
    failed = 0
    for rec in qs:
        if not (rec.expert_email or "").strip():
            rec.status = GeneratedEmail.Status.SEND_FAILED
            rec.save(update_fields=["status", "updated_date"])
            failed += 1
            continue
        try:
            ses_message_id = send_outreach_email(
                rec.expert_email,
                rec.email_subject,
                rec.email_body,
                reply_to=reply_to_list or None,
                cc=cc_list or None,
                from_email=from_email,
            )
            if ses_message_id is None:
                GeneratedEmail.objects.filter(id=rec.id).update(
                    status=GeneratedEmail.Status.SEND_FAILED,
                    updated_date=timezone.now(),
                )
                failed += 1
                continue
            GeneratedEmail.objects.filter(id=rec.id).update(
                status=GeneratedEmail.Status.SENT,
                channels=[GeneratedEmail.Channel.EMAIL],
                ses_message_id=ses_message_id,
                updated_date=timezone.now(),
            )
            ExpertPersist.mark_last_email_sent_at(rec.expert_email or "")
            try:
                grant_invited_expert_access_for_send(generated_email=rec)
            except Exception:
                # Don't let an access-grant failure mask a successful send.
                logger.exception("Grant access on send failed id=%s", rec.id)
            sent += 1
        except Exception:
            logger.exception("Send to expert failed id=%s", rec.id)
            GeneratedEmail.objects.filter(id=rec.id).update(
                status=GeneratedEmail.Status.SEND_FAILED,
                updated_date=timezone.now(),
            )
            failed += 1
    return {"sent": sent, "failed": failed}


@app.task(
    queue=QUEUE_AGENTS,
    soft_time_limit=GENERATION_TIME_LIMIT_SECONDS,
    time_limit=GENERATION_TIME_LIMIT_SECONDS + 10,
)
def generate_share_post_task(post_id: int, lock_key: str, token: str):
    """Write and cache the share post the API queued for ``post_id``."""
    SocialShareService().generate_and_cache(post_id, lock_key, token)


@app.task(
    queue=QUEUE_AGENTS,
    soft_time_limit=TRANSCRIPTION_TIME_LIMIT_SECONDS,
    time_limit=TRANSCRIPTION_TIME_LIMIT_SECONDS + 10,
)
def transcribe_recording_task(user_id: int, transcription_id: str):
    """Transcribe the recording the API queued."""
    TranscriptionService().run(user_id, transcription_id)


@app.task(bind=True, max_retries=3, default_retry_delay=60)
def screen_comment_task(self, comment_id: int) -> None:
    """Screen the comment with Jev, retrying while Jev is unavailable."""
    comment = RhCommentModel.objects.get(id=comment_id)
    try:
        ContentScreeningService().screen_comment(comment)
    except DecisionError as exc:
        raise self.retry(exc=exc)
