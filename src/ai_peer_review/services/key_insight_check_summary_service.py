"""AI summaries of reviewers' answers on key insight points, after an award."""

import logging

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q, QuerySet

from ai_peer_review.models import KeyInsightCheck, KeyInsightItemState
from ai_peer_review.prompts.proposal_review_prompts import (
    get_key_insight_check_summary_system_prompt,
)
from ai_peer_review.services.bedrock_llm_service import BedrockLLMService
from purchase.models import Purchase
from reputation.models import BountySolution
from researchhub_comment.models import RhCommentModel
from user.models import User

logger = logging.getLogger(__name__)

SUMMARY_MAX = 600
_MAX_OUTPUT_TOKENS = 300
# The sweep looks at a limited batch each day, so one bad day cannot run up cost.
SWEEP_BATCH = 200


def _comment_type():
    return ContentType.objects.get_for_model(RhCommentModel)


def _awarded_review_ids(**solution_filter) -> QuerySet:
    return BountySolution.objects.filter(
        status=BountySolution.Status.AWARDED,
        content_type=_comment_type(),
        **solution_filter,
    ).values_list("object_id", flat=True)


def _tipped_review_ids() -> QuerySet:
    """Reviews the Foundation tipped: assessed like an awarded review."""
    return Purchase.objects.filter(
        content_type=_comment_type(),
        user=User.objects.get_foundation_account(),
    ).values_list("object_id", flat=True)


def checks_waiting_for_summary(
    bounty_id: int | None = None, review_id: int | None = None
) -> QuerySet:
    """
    Answers on awarded or Foundation-tipped reviews, on decided points, with a
    note and no summary yet. Answers on other reviews never get one.
    """
    rewarded = Q(comment_id__in=_tipped_review_ids())
    if bounty_id:
        rewarded = Q(comment_id__in=_awarded_review_ids(bounty_id=bounty_id))
    else:
        rewarded |= Q(comment_id__in=_awarded_review_ids())
    checks = KeyInsightCheck.objects.filter(
        rewarded,
        summary__isnull=True,
        item__state__in=(
            KeyInsightItemState.CONFIRMED,
            KeyInsightItemState.NOT_CONFIRMED,
        ),
    ).exclude(note="")
    if bounty_id:
        checks = checks.filter(item__bounty_id=bounty_id)
    if review_id:
        checks = checks.filter(item__key_insight__proposal_review_id=review_id)
    return checks.select_related("item").order_by("id")


class KeyInsightCheckSummaryService:
    def __init__(self, llm: BedrockLLMService | None = None) -> None:
        self._llm = llm

    def summarize(self, checks) -> tuple[int, int]:
        """Returns (written, failed). A failed answer is left without one."""
        written = failed = 0
        for check in checks:
            if self._summarize(check):
                written += 1
            else:
                failed += 1
        return written, failed

    def _summarize(self, check: KeyInsightCheck) -> bool:
        llm = self._llm or BedrockLLMService()
        self._llm = llm
        try:
            raw = llm.invoke(
                get_key_insight_check_summary_system_prompt(),
                self._user_prompt(check),
                max_tokens=_MAX_OUTPUT_TOKENS,
                temperature=0.0,
            )
        except Exception:
            logger.exception("Answer summary failed check=%s", check.id)
            return False
        summary = " ".join((raw or "").split())[:SUMMARY_MAX]
        if not summary:
            logger.warning("Answer summary empty check=%s", check.id)
            return False
        KeyInsightCheck.objects.filter(pk=check.id, summary__isnull=True).update(
            summary=summary
        )
        return True

    @staticmethod
    def _user_prompt(check: KeyInsightCheck) -> str:
        item = check.item
        return "\n".join(
            [
                f"POINT: {item.label}",
                f"DESCRIPTION: {item.description or '-'}",
                f"QUESTION: {item.reviewer_question or '-'}",
                f"VERDICT: {check.verdict}",
                "ANSWER:",
                check.note.strip(),
            ]
        )
