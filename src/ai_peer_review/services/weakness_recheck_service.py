"""
Weakness re-check after a proposal update.

The AI only suggests: a fixed point gets ``fix_suggested_at`` and the reason
with the quote (``fix_note``, for editors). The point stays listed until an
editor accepts or dismisses the suggestion
(``EditorFlowService.update_item``). The re-check never retires, adds or
rewords a point.
"""

import logging
import re
import time

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from ai_peer_review.models import (
    KeyInsightItemType,
    ProposalKeyInsight,
    ProposalKeyInsightItem,
    ProposalReview,
    RecheckStatus,
    Status,
)
from ai_peer_review.prompts.proposal_review_prompts import (
    build_weakness_recheck_user_prompt,
    get_weakness_recheck_system_prompt,
)
from ai_peer_review.services.auto_run_guards import (
    WEAKNESS_RECHECK,
    AutoRunGuardsService,
)
from ai_peer_review.services.bedrock_llm_service import BedrockLLMService
from ai_peer_review.services.proposal_review_scoring import parse_json_response
from ai_peer_review.services.proposal_review_service import (
    get_proposal_markdown,
    proposal_input_hash,
)
from research_ai.services.tracing_service import trace_operation

logger = logging.getLogger(__name__)

_MAX_OUTPUT_TOKENS = 1024
# A quote shorter than this proves little ("we will", "see Methods").
EVIDENCE_MIN = 30
EVIDENCE_MAX = 300
FIX_NOTE_MAX = 700
_HASH_TTL_SECONDS = 30 * 24 * 3600

DONE = "done"
UNCHANGED = "unchanged"
NOTHING_TO_CHECK = "nothing_to_check"
LIMIT = "limit"
FAILED = "failed"


def _hash_key(review_id: int) -> str:
    return f"ai_peer_review:recheck:hash:{review_id}"


def listed_weaknesses(key_insight: ProposalKeyInsight) -> list[ProposalKeyInsightItem]:
    """Active weaknesses the AI has not already flagged as fixed."""
    return [
        item
        for item in key_insight.items.prefetch_related("checks").order_by("order", "id")
        if item.item_type == KeyInsightItemType.WEAKNESS
        and item.is_active
        and item.fix_suggested_at is None
    ]


def _weaknesses_prompt_text(items) -> str:
    return "\n".join(
        f"- id {item.id}: {item.label} - {item.description}" for item in items
    )


def _normalized(text: str) -> str:
    """Lower case, without markdown marks, runs of spaces as one space."""
    text = re.sub(r"[*_#>`~\[\]|]", " ", text or "")
    return re.sub(r"\s+", " ", text).strip().lower()


def _fixes(data: object, allowed: set[int], proposal_text: str) -> dict[int, str]:
    """
    The fixed points the answer can back up: each needs a quote copied from
    the updated proposal, and the quote must really be in it.
    """
    if not isinstance(data, dict) or not isinstance(data.get("fixed"), list):
        raise ValueError("Re-check response must be {'fixed': [...]}")
    text = _normalized(proposal_text)
    fixes: dict[int, str] = {}
    for row in data["fixed"]:
        if not isinstance(row, dict):
            continue
        item_id = row.get("id")
        if isinstance(item_id, bool) or not isinstance(item_id, int):
            continue
        if item_id not in allowed:
            continue
        quote = row.get("evidence")
        reason = row.get("reason")
        if not isinstance(quote, str) or not isinstance(reason, str):
            continue
        quote = quote.strip().strip('"').strip()
        if len(quote) < EVIDENCE_MIN or _normalized(quote) not in text:
            logger.info("weakness re-check: point %s has no quote to back it", item_id)
            continue
        note = f'{reason.strip()[:300]} Quote: "{quote[:EVIDENCE_MAX]}"'
        fixes[item_id] = note[:FIX_NOTE_MAX]
    return fixes


class WeaknessRecheckService:
    def __init__(self, llm: BedrockLLMService | None = None) -> None:
        self._llm = llm

    def run(self, review_id: int) -> str:
        with trace_operation(
            "ai_peer_review.weakness_recheck",
            span_type="task",
            metadata={"review_id": review_id},
        ):
            return self._run(review_id)

    def _run(self, review_id: int) -> str:
        review = ProposalReview.objects.select_related("unified_document").get(
            pk=review_id
        )
        key_insight = ProposalKeyInsight.objects.filter(
            proposal_review=review, status=Status.COMPLETED
        ).first()
        if key_insight is None:
            AutoRunGuardsService.set_recheck_status([review_id], RecheckStatus.DONE)
            return NOTHING_TO_CHECK
        weaknesses = listed_weaknesses(key_insight)
        if not weaknesses:
            AutoRunGuardsService.set_recheck_status([review_id], RecheckStatus.DONE)
            return NOTHING_TO_CHECK

        try:
            text = get_proposal_markdown(review.unified_document)
            text_hash = proposal_input_hash(text)
            if cache.get(_hash_key(review_id)) == text_hash:
                AutoRunGuardsService.set_recheck_status([review_id], RecheckStatus.DONE)
                return UNCHANGED
            if not AutoRunGuardsService.take_daily_slot(
                WEAKNESS_RECHECK, review.unified_document_id
            ):
                AutoRunGuardsService.set_recheck_status(
                    [review_id], RecheckStatus.SKIPPED_LIMIT
                )
                return LIMIT

            t0 = time.monotonic()
            llm = self._llm or BedrockLLMService()
            raw = llm.invoke(
                get_weakness_recheck_system_prompt(),
                build_weakness_recheck_user_prompt(
                    text, _weaknesses_prompt_text(weaknesses)
                ),
                max_tokens=_MAX_OUTPUT_TOKENS,
                temperature=0.0,
            )
            fixed = _fixes(
                parse_json_response(raw), {item.id for item in weaknesses}, text
            )
            self._apply(key_insight, weaknesses, fixed)
            cache.set(_hash_key(review_id), text_hash, _HASH_TTL_SECONDS)
            logger.info(
                "weakness re-check review=%s checked=%s fixed=%s in %.1fs",
                review_id,
                len(weaknesses),
                len(fixed),
                time.monotonic() - t0,
            )
            return DONE
        except Exception:
            logger.exception("Weakness re-check failed for review %s", review_id)
            AutoRunGuardsService.set_recheck_status([review_id], RecheckStatus.FAILED)
            return FAILED

    @staticmethod
    def _apply(key_insight, weaknesses, fixed: dict[int, str]) -> None:
        now = timezone.now()
        with transaction.atomic():
            ProposalKeyInsight.objects.select_for_update().filter(
                pk=key_insight.pk
            ).first()
            changed = []
            for item in weaknesses:
                if item.id not in fixed:
                    continue
                item.refresh_from_db()
                if not item.is_active or item.fix_suggested_at is not None:
                    continue
                item.fix_suggested_at = now
                item.fix_note = fixed[item.id]
                item.updated_date = now
                changed.append(item)
            if changed:
                ProposalKeyInsightItem.objects.bulk_update(
                    changed,
                    ["fix_suggested_at", "fix_note", "updated_date"],
                )
            key_insight.rechecked_at = now
            key_insight.recheck_status = RecheckStatus.DONE
            key_insight.save(
                update_fields=["rechecked_at", "recheck_status", "updated_date"]
            )
