import logging
import time
from collections.abc import Sequence
from typing import Any

from django.contrib.contenttypes.models import ContentType
from django.db import transaction

from ai_peer_review.models import (
    KeyInsightItemKind,
    KeyInsightItemSource,
    KeyInsightItemState,
    KeyInsightItemType,
    ProposalKeyInsight,
    ProposalKeyInsightItem,
    ProposalReview,
    Status,
)
from ai_peer_review.prompts.proposal_review_prompts import (
    build_proposal_key_insights_user_prompt,
    get_proposal_key_insights_system_prompt,
)
from ai_peer_review.services.bedrock_llm_service import BedrockLLMService
from ai_peer_review.services.proposal_review_comment_service import (
    get_proposal_review_ai_expert_comment,
)
from ai_peer_review.services.proposal_review_scoring import parse_json_response
from ai_peer_review.services.proposal_review_service import (
    get_proposal_markdown,
)
from research_ai.services.tracing_service import trace_operation
from researchhub_comment.constants.rh_comment_thread_types import COMMUNITY_REVIEW
from researchhub_comment.models import RhCommentModel
from researchhub_document.models import ResearchhubUnifiedDocument
from user.models import User

logger = logging.getLogger(__name__)

# Items whose outcome an award set; a re-run may only reword them.
DECIDED_STATES = (
    KeyInsightItemState.CONFIRMED,
    KeyInsightItemState.NOT_CONFIRMED,
)


class ProposalKeyInsightsService:
    """Generate proposal key insights (TLDR + strengths/weaknesses) via Bedrock."""

    _MAX_HUMAN_REVIEWS_TOTAL = 30000
    _MAX_LLM_TOKENS = 4096

    def __init__(self, llm: BedrockLLMService | None = None) -> None:
        self._llm = llm

    @staticmethod
    def _get_ai_peer_review_comment_plain_text(review: ProposalReview) -> str:
        """
        Body text of the platform AI review comment (TIPTAP as plain text), if the
        upserted comment row exists.
        """
        c = get_proposal_review_ai_expert_comment(review)
        if c is None:
            return ""
        return (c.plain_text or "").strip()

    @staticmethod
    def _get_rhf_endorsed_human_reviews(
        unified_document: ResearchhubUnifiedDocument,
    ) -> str:
        text, _comment_ids = ProposalKeyInsightsService._get_human_review_blocks(
            unified_document
        )
        return text

    @staticmethod
    def _get_human_review_blocks(
        unified_document: ResearchhubUnifiedDocument,
    ) -> tuple[str, list[int]]:
        """
        Top-level community reviews on the proposal post whose Review row is
        marked assessed. Excludes the AI review user since
        the AI review is provided separately as ai_review_summary.
        """
        post = unified_document.posts.first()
        if not post:
            return "", []

        post_ct = ContentType.objects.get_for_model(post)
        ai_user = User.objects.get_ai_expert_account()

        qs = RhCommentModel.objects.filter(
            thread__content_type=post_ct,
            thread__object_id=post.id,
            comment_type=COMMUNITY_REVIEW,
            parent__isnull=True,
            is_removed=False,
            reviews__is_assessed=True,
        )
        if ai_user is not None:
            qs = qs.exclude(created_by=ai_user)
        qs = qs.distinct().order_by("created_date", "id")

        blocks: list[str] = []
        comment_ids: list[int] = []
        for idx, comment in enumerate(qs, start=1):
            comment_ids.append(comment.id)
            rev = comment.reviews.first()
            if rev is not None and rev.score is not None:
                header = f"Reviewer {idx} (score {rev.score:g}/5):"
            else:
                header = f"Reviewer {idx}:"

            body = (comment.plain_text or "").strip()

            blocks.append(f"{header}\n{body}")

        out = "\n\n".join(blocks).strip()
        cap = ProposalKeyInsightsService._MAX_HUMAN_REVIEWS_TOTAL
        if len(out) > cap:
            return out[:cap] + "\n[TRUNCATED FOR LENGTH]", comment_ids
        return out, comment_ids

    @staticmethod
    def _optional_text(row: dict, key: str, limit: int) -> str | None:
        value = row.get(key)
        if not isinstance(value, str):
            return None
        value = value.strip()
        return value[:limit] or None

    @staticmethod
    def _row_list(raw: object, limit: int = 5) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if not isinstance(raw, list):
            return out
        for row in raw[:limit]:
            if not isinstance(row, dict):
                continue
            label = (row.get("label") or "").strip()[:200]
            desc = (row.get("description") or "").strip()
            if not label:
                continue
            source_review = row.get("source_review")
            if isinstance(source_review, bool) or not isinstance(source_review, int):
                source_review = None
            kind = row.get("kind")
            if kind not in KeyInsightItemKind.values:
                kind = KeyInsightItemKind.SCIENTIFIC
            out.append(
                {
                    "label": label,
                    "description": desc,
                    "kind": kind,
                    "section": ProposalKeyInsightsService._optional_text(
                        row, "section", 128
                    ),
                    "reviewer_question": ProposalKeyInsightsService._optional_text(
                        row, "reviewer_question", 1000
                    ),
                    "source_review": source_review,
                }
            )
        return out

    _FACT_LIMIT = 6

    @staticmethod
    def _parse_facts(raw: object) -> list[dict[str, str]]:
        """``facts``: short label/value pairs (Asks, Runs, Tests, Team)."""
        out: list[dict[str, str]] = []
        if not isinstance(raw, list):
            return out
        for row in raw[: ProposalKeyInsightsService._FACT_LIMIT]:
            if not isinstance(row, dict):
                continue
            label = row.get("label")
            value = row.get("value")
            if not isinstance(label, str) or not isinstance(value, str):
                continue
            label, value = label.strip()[:40], value.strip()[:200]
            if label and value:
                out.append({"label": label, "value": value})
        return out

    @staticmethod
    def _parse_rewrites(raw: object) -> dict[int, dict[str, str]]:
        """``rewrites``: new wording for decided items, keyed by item id."""
        out: dict[int, dict[str, str]] = {}
        if not isinstance(raw, list):
            return out
        for row in raw:
            if not isinstance(row, dict):
                continue
            item_id = row.get("id")
            if isinstance(item_id, bool) or not isinstance(item_id, int):
                continue
            label = (row.get("label") or "").strip()[:200]
            desc = (row.get("description") or "").strip()
            if label:
                out[item_id] = {"label": label, "description": desc}
        return out

    @staticmethod
    def _apply_rewrites(
        key_insight: ProposalKeyInsight, rewrites: dict[int, dict[str, str]]
    ) -> None:
        """
        After an award the model may reword decided items to reflect the
        reviewers' notes. Only label and description change: the state comes
        from the reviewers and the editor, never from the model.
        """
        if not rewrites:
            return
        for item in key_insight.items.filter(
            pk__in=rewrites.keys(), state__in=DECIDED_STATES
        ):
            item.label = rewrites[item.id]["label"]
            item.description = rewrites[item.id]["description"]
            item.save(update_fields=["label", "description", "updated_date"])

    @staticmethod
    def _parse_strengths_weaknesses(
        data: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return (
            ProposalKeyInsightsService._row_list(data.get("strengths")),
            ProposalKeyInsightsService._row_list(data.get("weaknesses")),
        )

    @staticmethod
    def _build_items(
        key_insight: ProposalKeyInsight,
        strengths: Sequence[dict[str, Any]],
        weaknesses: Sequence[dict[str, Any]],
        *,
        review_comment_ids: Sequence[int] = (),
        order_start: dict[str, int] | None = None,
    ) -> list[ProposalKeyInsightItem]:
        """
        New ``clear`` items from the model output. ``source_review`` (the
        1-based reviewer number in the prompt) marks items taken from a human
        review; ``order_start`` places them after items kept from earlier runs.
        """
        order_start = order_start or {}
        out: list[ProposalKeyInsightItem] = []
        for item_type, rows in (
            (KeyInsightItemType.STRENGTH, strengths),
            (KeyInsightItemType.WEAKNESS, weaknesses),
        ):
            start = order_start.get(item_type, 0)
            for i, row in enumerate(rows):
                source_comment_id = None
                n = row.get("source_review")
                if n is not None and 1 <= n <= len(review_comment_ids):
                    source_comment_id = review_comment_ids[n - 1]
                out.append(
                    ProposalKeyInsightItem(
                        key_insight=key_insight,
                        item_type=item_type,
                        label=row.get("label") or "",
                        description=row.get("description") or "",
                        section=row.get("section"),
                        kind=row.get("kind") or KeyInsightItemKind.SCIENTIFIC,
                        # Only scientific points go to reviewers.
                        reviewer_question=(
                            row.get("reviewer_question")
                            if row.get("kind") != KeyInsightItemKind.ADMINISTRATIVE
                            else None
                        ),
                        source=(
                            KeyInsightItemSource.REVIEW
                            if source_comment_id
                            else KeyInsightItemSource.AI
                        ),
                        source_comment_id=source_comment_id,
                        order=start + i,
                    )
                )
        return out

    @staticmethod
    def _kept_items(key_insight: ProposalKeyInsight) -> list[ProposalKeyInsightItem]:
        """Items a re-run keeps: everything an editor or a bounty touched."""
        return list(
            key_insight.items.exclude(state=KeyInsightItemState.CLEAR).prefetch_related(
                "checks"
            )
        )

    @staticmethod
    def _kept_items_prompt_text(kept: Sequence[ProposalKeyInsightItem]) -> str:
        lines: list[str] = []
        for item in kept:
            lines.append(
                f"- id {item.id}, {item.item_type}, {item.kind}, {item.state}: "
                f"{item.label} - {item.description}"
            )
            if item.state in DECIDED_STATES:
                for check in item.checks.all():
                    note = (check.note or "").strip().replace("\n", " ")[:500]
                    lines.append(
                        f"    reviewer verdict: {check.verdict}"
                        + (f"; note: {note}" if note else "")
                    )
        return "\n".join(lines)

    def run(self, review_id: int, *, force: bool = False) -> ProposalKeyInsight:
        """
        Generate and store proposal **key insights** (TLDR plus strengths/weaknesses).

        Requires ``ProposalReview`` to have finished the main AI review
        (``status == Status.COMPLETED``). Calls Bedrock with a prompt built from:

        - Proposal body (markdown),
        - Optional RFP / funding-opportunity (grant) context when the review is linked
          to a grant,
        - The platform AI peer-review comment for this review (plain text),
        - Assessed human community reviews on the proposal post.

        Parses the model JSON (``tldr``, ``strengths``, ``weaknesses``), then persists
        ``ProposalKeyInsight`` and related ``ProposalKeyInsightItem`` rows. With
        ``force=False``, skips the LLM when a completed key insight already exists.
        """
        # Tagged with the review so Braintrust can add this cost to the review's.
        with trace_operation(
            "ai_peer_review.key_insights",
            span_type="task",
            metadata={"review_id": review_id},
        ):
            return self._run(review_id, force=force)

    def _run(self, review_id: int, *, force: bool) -> ProposalKeyInsight:
        review = ProposalReview.objects.select_related("unified_document", "grant").get(
            pk=review_id
        )
        if review.status != Status.COMPLETED:
            raise ValueError(
                f"Proposal review {review_id} must be completed "
                f"(status={review.status!r})."
            )

        key_insight, _created = ProposalKeyInsight.objects.get_or_create(
            proposal_review=review,
        )
        if key_insight.status == Status.COMPLETED and not force:
            return key_insight

        key_insight.status = Status.PROCESSING
        key_insight.error_message = ""
        key_insight.save(update_fields=["status", "error_message", "updated_date"])

        t0 = time.monotonic()
        llm = self._llm or BedrockLLMService()

        try:
            proposal_text = get_proposal_markdown(review.unified_document)
            rfp_context = None
            if review.grant_id and review.grant is not None:
                rfp_context = review.grant.get_llm_context_text()
            ai_summary = self._get_ai_peer_review_comment_plain_text(review)
            human, review_comment_ids = self._get_human_review_blocks(
                review.unified_document
            )
            kept = self._kept_items(key_insight)
            system = get_proposal_key_insights_system_prompt()
            user = build_proposal_key_insights_user_prompt(
                proposal_text,
                rfp_context=rfp_context,
                ai_review_summary=ai_summary,
                human_reviews_text=human,
                kept_insights_text=self._kept_items_prompt_text(kept),
            )
            raw = llm.invoke(
                system,
                user,
                max_tokens=self._MAX_LLM_TOKENS,
                temperature=0.0,
            )
            data = parse_json_response(raw)
            if not isinstance(data, dict):
                raise ValueError("Key insights response JSON must be an object")
            tldr = (data.get("tldr") or "").strip()
            facts = self._parse_facts(data.get("facts"))
            rewrites = self._parse_rewrites(data.get("rewrites"))
            strengths, weaknesses = self._parse_strengths_weaknesses(data)
            elapsed = time.monotonic() - t0

            with transaction.atomic():
                key_insight.tldr = tldr
                key_insight.facts = facts
                key_insight.llm_model = llm.model_id
                key_insight.processing_time = elapsed
                key_insight.status = Status.COMPLETED
                key_insight.error_message = ""
                key_insight.save(
                    update_fields=[
                        "tldr",
                        "facts",
                        "llm_model",
                        "processing_time",
                        "status",
                        "error_message",
                        "updated_date",
                    ]
                )
                # Keep what editors marked, bounties reviewed or awards
                # decided; replace only the untouched ("clear") items.
                key_insight.items.filter(state=KeyInsightItemState.CLEAR).delete()
                self._apply_rewrites(key_insight, rewrites)
                order_start: dict[str, int] = {}
                for item in key_insight.items.all():
                    order_start[item.item_type] = max(
                        order_start.get(item.item_type, 0), item.order + 1
                    )
                items = self._build_items(
                    key_insight,
                    strengths,
                    weaknesses,
                    review_comment_ids=review_comment_ids,
                    order_start=order_start,
                )
                if items:
                    ProposalKeyInsightItem.objects.bulk_create(items)

        except Exception as e:
            logger.exception("Proposal key insights failed for review %s", review_id)
            key_insight.status = Status.FAILED
            key_insight.error_message = str(e)[:4000]
            if key_insight.processing_time is None:
                key_insight.processing_time = time.monotonic() - t0
            key_insight.save(
                update_fields=[
                    "status",
                    "error_message",
                    "processing_time",
                    "updated_date",
                ]
            )

        return key_insight
