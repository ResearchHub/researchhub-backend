"""AI summaries of reviewers' answers to key insight points, written after an award."""

import logging

from django.contrib.contenttypes.models import ContentType

from ai_peer_review.models import KeyInsightCheck
from ai_peer_review.prompts.proposal_review_prompts import (
    get_key_insight_check_summary_system_prompt,
)
from ai_peer_review.services.bedrock_llm_service import BedrockLLMService
from reputation.related_models.bounty import BountySolution
from researchhub_comment.models import RhCommentModel

logger = logging.getLogger(__name__)

_MAX_SUMMARY_LENGTH = 600
_MAX_OUTPUT_TOKENS = 300


class KeyInsightCheckSummaryService:
    def __init__(self, llm: BedrockLLMService | None = None) -> None:
        self._llm = llm

    def summarize_for_bounty(self, bounty_id: int) -> int:
        """
        Write a summary for each check on this bounty's points whose review was
        awarded. Skips checks that already have one or have no note. A failed
        check is logged and left null. Returns how many summaries were written.
        """
        awarded_comment_ids = BountySolution.objects.filter(
            bounty_id=bounty_id,
            status=BountySolution.Status.AWARDED,
            content_type=ContentType.objects.get_for_model(RhCommentModel),
        ).values_list("object_id", flat=True)
        checks = (
            KeyInsightCheck.objects.filter(
                item__bounty_id=bounty_id,
                comment_id__in=list(awarded_comment_ids),
                summary__isnull=True,
            )
            .exclude(note="")
            .select_related("item")
        )
        written = 0
        for check in checks:
            if self._summarize(check):
                written += 1
        return written

    def _summarize(self, check: KeyInsightCheck) -> bool:
        if not check.note.strip():
            return False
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
            logger.exception("Check summary failed check=%s", check.id)
            return False
        summary = " ".join((raw or "").split())[:_MAX_SUMMARY_LENGTH]
        if not summary:
            logger.warning("Check summary empty check=%s", check.id)
            return False
        updated = KeyInsightCheck.objects.filter(
            pk=check.id, summary__isnull=True
        ).update(summary=summary)
        return bool(updated)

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
