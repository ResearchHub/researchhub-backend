import contextlib
import logging
import uuid

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist
from django.utils import timezone

from ai_peer_review.constants import (
    AI_REVIEW_SAVE_DELAY_SECONDS_DEFAULT,
    AUTO_KI_DAILY_CAP_PER_REVIEW_DEFAULT,
    AUTO_PR_DAILY_CAP_PER_GRANT_DEFAULT,
)
from ai_peer_review.models import (
    KeyInsightItemState,
    ProposalKeyInsightItem,
    ProposalReview,
    Status,
)
from ai_peer_review.services.proposal_review_service import (
    get_proposal_markdown,
    proposal_input_hash,
)
from reputation.related_models.bounty import Bounty
from researchhub_comment.constants.rh_comment_thread_types import COMMUNITY_REVIEW
from researchhub_comment.models import RhCommentModel
from researchhub_document.models import ResearchhubUnifiedDocument

logger = logging.getLogger(__name__)


class AutoRunGuardsService:
    """Guards for auto-run proposal review and key-insights Celery tasks."""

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
            cache.add(cache_key, 1, ttl_seconds)
            return 1

    @staticmethod
    def _decr_daily_count(cache_key: str) -> None:
        with contextlib.suppress(ValueError):
            cache.decr(cache_key)

    @staticmethod
    def save_delay_seconds() -> int:
        return AutoRunGuardsService._setting(
            "AI_REVIEW_SAVE_DELAY_SECONDS", AI_REVIEW_SAVE_DELAY_SECONDS_DEFAULT
        )

    @staticmethod
    def _save_token_key(post_id: int) -> str:
        return f"ai_peer_review:auto:pr:save:{post_id}"

    @staticmethod
    def new_save_token(post_id: int) -> str:
        """
        Record a proposal save and return its token. A later save replaces the
        token, so only the run scheduled by the last save goes ahead.
        """
        token = uuid.uuid4().hex
        ttl = AutoRunGuardsService.save_delay_seconds() * 2 + 3600
        cache.set(AutoRunGuardsService._save_token_key(post_id), token, ttl)
        return token

    @staticmethod
    def is_latest_save(post_id: int, token: str) -> bool:
        """
        True when no newer save replaced ``token``. A token missing from the cache
        (evicted) counts as latest; the input hash still skips duplicate runs.
        """
        current = cache.get(AutoRunGuardsService._save_token_key(post_id))
        return current is None or current == token

    @staticmethod
    def current_input_hash(review: ProposalReview) -> str | None:
        try:
            return proposal_input_hash(get_proposal_markdown(review.unified_document))
        except Exception:
            logger.exception("current_input_hash failed review=%s", review.id)
            return None

    @staticmethod
    def editor_has_started(review: ProposalReview) -> bool:
        """
        True once an editor acted on this proposal: any key insight item is no
        longer ``clear``, or a review bounty on the proposal is open or in
        assessment. From then on saves stop re-running the AI on their own.
        """
        if (
            ProposalKeyInsightItem.objects.filter(
                key_insight__proposal_review__unified_document_id=(
                    review.unified_document_id
                )
            )
            .exclude(state=KeyInsightItemState.CLEAR)
            .exists()
        ):
            return True
        return Bounty.objects.filter(
            unified_document_id=review.unified_document_id,
            bounty_type=Bounty.Type.REVIEW,
            status__in=(Bounty.OPEN, Bounty.ASSESSMENT),
        ).exists()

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
    def should_skip_proposal_review(
        review: ProposalReview,
        *,
        force: bool = False,
    ) -> tuple[bool, str]:
        """
        Auto-run proposal review guards.

        * Always skip if no grant (management / product rule).
        * Skip if a run is already in flight (PROCESSING).
        * Unless ``force``:
          * skip when the proposal text matches what the last completed run read;
          * skip once an editor has started (see :meth:`editor_has_started`);
          * per-grant daily cap.
        """
        if review.grant_id is None:
            return True, "no_grant"

        if review.status == Status.PROCESSING:
            return True, "processing"

        if force:
            return False, ""

        if (
            review.status == Status.COMPLETED
            and review.last_input_hash
            and AutoRunGuardsService.current_input_hash(review)
            == review.last_input_hash
        ):
            return True, "unchanged"

        if AutoRunGuardsService.editor_has_started(review):
            return True, "editor_started"

        cap = AutoRunGuardsService._setting(
            "AUTO_PR_DAILY_CAP_PER_GRANT", AUTO_PR_DAILY_CAP_PER_GRANT_DEFAULT
        )
        day = AutoRunGuardsService._today_key_part()
        cap_key = f"ai_peer_review:auto:pr:cap:{review.grant_id}:{day}"
        count = AutoRunGuardsService._incr_daily_count(cap_key)
        if count > cap:
            AutoRunGuardsService._decr_daily_count(cap_key)
            return True, "daily_cap"

        return False, ""

    @staticmethod
    def should_skip_key_insights(
        review: ProposalReview,
        *,
        force: bool = False,
    ) -> tuple[bool, str]:
        """
        Auto-run key insights guards.

        * Requires completed proposal review.
        * Skip if key insight row is already processing.
        * Unless ``force``: require at least one assessed comment on the proposal post
          and per-review daily cap.
        """
        if review.status != Status.COMPLETED:
            return True, "proposal_review_not_completed"

        try:
            ki = review.key_insight
        except ObjectDoesNotExist:
            ki = None
        if ki is not None and ki.status == Status.PROCESSING:
            return True, "key_insight_processing"

        if force:
            return False, ""

        ud = review.unified_document
        if not AutoRunGuardsService.has_assessed_comment_on_proposal_post(ud):
            return True, "no_assessed_comments"

        cap = AutoRunGuardsService._setting(
            "AUTO_KI_DAILY_CAP_PER_REVIEW", AUTO_KI_DAILY_CAP_PER_REVIEW_DEFAULT
        )
        day = AutoRunGuardsService._today_key_part()
        cap_key = f"ai_peer_review:auto:ki:cap:{review.id}:{day}"
        count = AutoRunGuardsService._incr_daily_count(cap_key)
        if count > cap:
            AutoRunGuardsService._decr_daily_count(cap_key)
            return True, "daily_cap"

        return False, ""
