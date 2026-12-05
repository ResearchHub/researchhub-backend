import contextlib
import logging
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist
from django.utils import timezone

from ai_peer_review.constants import (
    AI_KEY_INSIGHTS_DAILY_CAP_PER_PROPOSAL_DEFAULT,
    AI_KEY_INSIGHTS_DELAY_SECONDS_DEFAULT,
    AI_REVIEW_DAILY_CAP_PER_PROPOSAL_DEFAULT,
    AI_REVIEW_SAVE_DELAY_SECONDS_DEFAULT,
    AI_RUN_LOCK_SECONDS,
    AI_RUN_STALE_SECONDS,
    AI_WEAKNESS_RECHECK_DAILY_CAP_PER_PROPOSAL_DEFAULT,
)
from ai_peer_review.models import (
    ProposalKeyInsight,
    ProposalReview,
    RecheckStatus,
    Status,
)
from ai_peer_review.services.editor_flow import (
    editor_flow_enabled,
    editor_has_started,
)
from ai_peer_review.services.proposal_review_service import (
    get_proposal_markdown,
    proposal_input_hash,
)
from researchhub_comment.constants.rh_comment_thread_types import COMMUNITY_REVIEW
from researchhub_comment.models import RhCommentModel
from researchhub_document.models import ResearchhubUnifiedDocument

logger = logging.getLogger(__name__)

# Run kinds, used in cache keys and caps.
REVIEW = "pr"
KEY_INSIGHTS = "ki"
WEAKNESS_RECHECK = "rc"

# Skip reasons.
SKIP_DAILY_LIMIT = "daily_limit"
SKIP_UNCHANGED = "unchanged"
SKIP_EDITOR_STARTED = "editor_started"


class AutoRunGuardsService:
    """
    Cost limits for the AI review and key-insights Celery tasks.

    - A trigger waits a delay; a newer trigger replaces it (tokens).
    - The AI review is skipped when the proposal text is unchanged.
    - Every run, forced or not, counts against a cap per proposal per day.
    - One run per proposal and kind at a time (cache lock); a trigger during a
      run asks for one follow-up run.
    """

    @staticmethod
    def _setting(name: str, default: int) -> int:
        return int(getattr(settings, name, default))

    @staticmethod
    def _today_key_part() -> str:
        return timezone.now().strftime("%Y%m%d")

    @staticmethod
    def _incr_daily_count(cache_key: str, ttl_seconds: int = 86400) -> int:
        try:
            return cache.incr(cache_key)
        except ValueError:
            if cache.add(cache_key, 1, ttl_seconds):
                return 1
            return cache.incr(cache_key)

    @staticmethod
    def _decr_daily_count(cache_key: str) -> None:
        with contextlib.suppress(ValueError):
            cache.decr(cache_key)

    # Delays and tokens

    @staticmethod
    def delay_seconds(kind: str) -> int:
        if kind == REVIEW:
            return AutoRunGuardsService._setting(
                "AI_REVIEW_SAVE_DELAY_SECONDS", AI_REVIEW_SAVE_DELAY_SECONDS_DEFAULT
            )
        return AutoRunGuardsService._setting(
            "AI_KEY_INSIGHTS_DELAY_SECONDS", AI_KEY_INSIGHTS_DELAY_SECONDS_DEFAULT
        )

    @staticmethod
    def _token_key(kind: str, object_id: int) -> str:
        return f"ai_peer_review:auto:{kind}:token:{object_id}"

    @staticmethod
    def new_token(kind: str, object_id: int) -> str:
        """
        Record a trigger and return its token. A later trigger replaces the
        token, so only the run scheduled by the last trigger goes ahead.
        """
        token = uuid.uuid4().hex
        ttl = AutoRunGuardsService.delay_seconds(kind) * 2 + 3600
        cache.set(AutoRunGuardsService._token_key(kind, object_id), token, ttl)
        return token

    @staticmethod
    def is_latest_token(kind: str, object_id: int, token: str) -> bool:
        """
        True when no newer trigger replaced ``token``. A token missing from the
        cache (evicted) counts as latest; the other guards still apply.
        """
        current = cache.get(AutoRunGuardsService._token_key(kind, object_id))
        return current is None or current == token

    # One run at a time

    @staticmethod
    def _lock_key(kind: str, review_id: int) -> str:
        return f"ai_peer_review:auto:{kind}:lock:{review_id}"

    @staticmethod
    def _follow_up_key(kind: str, review_id: int) -> str:
        return f"ai_peer_review:auto:{kind}:follow_up:{review_id}"

    @staticmethod
    def acquire_run_lock(kind: str, review_id: int) -> bool:
        """
        Take the run lock for this review. When another run holds it, ask that
        run for one follow-up run and return False.
        """
        key = AutoRunGuardsService._lock_key(kind, review_id)
        if cache.add(key, 1, AI_RUN_LOCK_SECONDS):
            return True
        cache.set(
            AutoRunGuardsService._follow_up_key(kind, review_id),
            1,
            AI_RUN_LOCK_SECONDS,
        )
        return False

    @staticmethod
    def release_run_lock(kind: str, review_id: int) -> bool:
        """Release the lock. True when a follow-up run was asked for meanwhile."""
        cache.delete(AutoRunGuardsService._lock_key(kind, review_id))
        follow_up_key = AutoRunGuardsService._follow_up_key(kind, review_id)
        if cache.get(follow_up_key):
            cache.delete(follow_up_key)
            return True
        return False

    # Caps

    @staticmethod
    def take_daily_slot(kind: str, unified_document_id: int) -> bool:
        """
        Count one run against the proposal's daily cap. False, with nothing
        counted, when the cap is reached.
        """
        day = AutoRunGuardsService._today_key_part()
        if kind == REVIEW:
            cap = AutoRunGuardsService._setting(
                "AI_REVIEW_DAILY_CAP_PER_PROPOSAL",
                AI_REVIEW_DAILY_CAP_PER_PROPOSAL_DEFAULT,
            )
        elif kind == WEAKNESS_RECHECK:
            cap = AutoRunGuardsService._setting(
                "AI_WEAKNESS_RECHECK_DAILY_CAP_PER_PROPOSAL",
                AI_WEAKNESS_RECHECK_DAILY_CAP_PER_PROPOSAL_DEFAULT,
            )
        else:
            cap = AutoRunGuardsService._setting(
                "AI_KEY_INSIGHTS_DAILY_CAP_PER_PROPOSAL",
                AI_KEY_INSIGHTS_DAILY_CAP_PER_PROPOSAL_DEFAULT,
            )
        cap_key = f"ai_peer_review:auto:{kind}:cap:{unified_document_id}:{day}"
        if AutoRunGuardsService._incr_daily_count(cap_key) > cap:
            AutoRunGuardsService._decr_daily_count(cap_key)
            return False

        return True

    @staticmethod
    def set_recheck_status(review_ids, status: str) -> None:
        """
        Write how the last requested run ended on the reviews' key insights.
        ``pending`` leaves ``rechecked_at`` as it is.
        """
        fields = {"recheck_status": status, "updated_date": timezone.now()}
        if status != RecheckStatus.PENDING:
            fields["rechecked_at"] = fields["updated_date"]
        ProposalKeyInsight.objects.filter(proposal_review_id__in=review_ids).update(
            **fields
        )

    # Guards

    @staticmethod
    def has_assessed_comment_on_proposal_post(
        unified_document: ResearchhubUnifiedDocument,
    ) -> bool:
        """True if any comment on the post has an assessed Review."""
        post = unified_document.posts.first()
        if not post:
            return False
        post_ct = ContentType.objects.get_for_model(post)
        return RhCommentModel.objects.filter(
            thread__content_type=post_ct,
            thread__object_id=post.id,
            comment_type=COMMUNITY_REVIEW,
            parent__isnull=True,
            is_removed=False,
            reviews__is_assessed=True,
        ).exists()

    @staticmethod
    def stale_before():
        """Runs still processing with no progress since this time are dead."""
        return timezone.now() - timedelta(seconds=AI_RUN_STALE_SECONDS)

    @staticmethod
    def is_running(row) -> bool:
        """
        True when ``row`` (a review or key insights) is processing and has made
        progress recently. A stale one was cut off (a worker stopped mid-run),
        so it no longer blocks a new run.
        """
        return (
            row.status == Status.PROCESSING
            and row.updated_date is not None
            and row.updated_date >= AutoRunGuardsService.stale_before()
        )

    @staticmethod
    def is_unchanged(review: ProposalReview) -> bool:
        """True when the proposal text matches what the last completed run read."""
        if review.status != Status.COMPLETED or not review.last_input_hash:
            return False
        try:
            text = get_proposal_markdown(review.unified_document)
        except Exception:
            logger.exception("is_unchanged: could not read review=%s", review.id)
            return False
        return proposal_input_hash(text) == review.last_input_hash

    @staticmethod
    def should_skip_proposal_review(
        review: ProposalReview,
        *,
        force: bool = False,
    ) -> tuple[bool, str]:
        """
        * Always skip if no grant (management / product rule).
        * Skip if a run is in flight (PROCESSING, not stale).
        * Unless ``force``: skip when the proposal text is unchanged.
        * Unless ``force``, with the editor flow on: skip once an editor has
          started (the caller notes that the proposal was edited).
        * Always: the proposal's daily cap.
        """
        if review.grant_id is None:
            return True, "no_grant"

        if AutoRunGuardsService.is_running(review):
            return True, "processing"

        if not force and AutoRunGuardsService.is_unchanged(review):
            return True, SKIP_UNCHANGED

        if not force and editor_flow_enabled(review) and editor_has_started(review):
            return True, SKIP_EDITOR_STARTED

        if not AutoRunGuardsService.take_daily_slot(REVIEW, review.unified_document_id):
            return True, SKIP_DAILY_LIMIT

        return False, ""

    @staticmethod
    def should_skip_key_insights(
        review: ProposalReview,
        *,
        force: bool = False,
    ) -> tuple[bool, str]:
        """
        * Requires completed proposal review.
        * Skip if the key insight row is processing (not stale).
        * Unless ``force``: require at least one assessed comment on the
          proposal post.
        * Always: the proposal's daily cap.
        """
        if review.status != Status.COMPLETED:
            return True, "proposal_review_not_completed"

        try:
            ki = review.key_insight
        except ObjectDoesNotExist:
            ki = None
        if ki is not None and AutoRunGuardsService.is_running(ki):
            return True, "key_insight_processing"

        if not force:
            ud = review.unified_document
            if not AutoRunGuardsService.has_assessed_comment_on_proposal_post(ud):
                return True, "no_assessed_comments"

        if not AutoRunGuardsService.take_daily_slot(
            KEY_INSIGHTS, review.unified_document_id
        ):
            return True, SKIP_DAILY_LIMIT

        return False, ""
