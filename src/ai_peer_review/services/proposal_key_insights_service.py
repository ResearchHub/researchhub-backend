import logging
import time
from datetime import datetime

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.utils import timezone

from ai_peer_review.models import (
    ProposalKeyInsight,
    ProposalKeyInsightItem,
    ProposalReview,
    RecheckStatus,
    Status,
)
from ai_peer_review.prompts.proposal_review_prompts import (
    build_proposal_key_insights_user_prompt,
    get_proposal_key_insights_system_prompt,
)
from ai_peer_review.services.bedrock_llm_service import BedrockLLMService
from ai_peer_review.services.editor_flow import editor_flow_enabled, merge_facts
from ai_peer_review.services.key_insight_points import (
    apply_run_output,
    current_points_prompt_text,
    filter_new_points,
    parse_run_output,
    proposal_changes_text,
    proposal_headings,
    retired_points_prompt_text,
)
from ai_peer_review.services.key_insight_review_history import (
    retired_points_history_text,
    review_body,
    review_header,
)
from ai_peer_review.services.proposal_review_comment_service import (
    get_proposal_review_ai_expert_comment,
)
from ai_peer_review.services.proposal_review_scoring import parse_json_response
from ai_peer_review.services.proposal_review_service import (
    get_proposal_markdown,
    proposal_input_hash,
)
from ai_peer_review.services.review_bounty_points import (
    list_open_points_in_bounty_text,
    send_new_points_to_review,
)
from research_ai.services.tracing_service import trace_operation
from researchhub_comment.constants.rh_comment_thread_types import COMMUNITY_REVIEW
from researchhub_comment.models import RhCommentModel
from researchhub_document.models import ResearchhubUnifiedDocument
from user.models import User

logger = logging.getLogger(__name__)


def _queue_auto_review_bounty(review_id: int) -> None:
    from ai_peer_review.tasks import auto_open_review_bounty

    auto_open_review_bounty.delay(review_id)


class ProposalKeyInsightsService:
    """
    Generate proposal key insights via Bedrock: a two-sentence summary, facts,
    and strengths and weaknesses that stay stable across runs (see
    ``key_insight_points``).
    """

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
        items: list[ProposalKeyInsightItem] | None = None,
        changed_at: datetime | None = None,
    ) -> str:
        """
        Top-level community reviews on the proposal post whose Review row is
        marked assessed. Excludes the AI review user since
        the AI review is provided separately as ai_review_summary.
        With ``items`` (the editor flow is on), each review has its date, its
        verdicts by point, and which of those points were fixed later.
        """
        post = unified_document.posts.first()
        if not post:
            return ""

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

        by_id = {item.id: item for item in items or []}
        blocks: list[str] = []
        for idx, comment in enumerate(qs, start=1):
            rev = comment.reviews.first()
            if items is not None:
                score = rev.score if rev is not None else None
                header = review_header(idx, score, comment.created_date, changed_at)
                blocks.append(f"{header}\n{review_body(comment, by_id)}")
                continue
            if rev is not None and rev.score is not None:
                header = f"Reviewer {idx} (score {rev.score:g}/5):"
            else:
                header = f"Reviewer {idx}:"

            body = (comment.plain_text or "").strip()

            blocks.append(f"{header}\n{body}")

        out = "\n\n".join(blocks).strip()
        cap = ProposalKeyInsightsService._MAX_HUMAN_REVIEWS_TOTAL
        if len(out) > cap:
            return out[:cap] + "\n[TRUNCATED FOR LENGTH]"
        return out

    @staticmethod
    def _points_for_prompt(
        key_insight: ProposalKeyInsight,
    ) -> tuple[list[ProposalKeyInsightItem], list[ProposalKeyInsightItem]]:
        """The active points, and the retired or removed ones, of a run."""
        items = list(key_insight.items.prefetch_related("checks"))
        active = [item for item in items if item.is_active]
        retired = [item for item in items if not item.is_active]
        return active, retired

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

        The prompt also lists the points already on the page. The model answers
        keep, update or retire for each, plus new points; the summary goes to
        ``summary_first`` / ``summary_second`` (and ``tldr`` for older clients).
        Points are never deleted (``key_insight_points``). Each run saves the
        proposal text it read; a later run sends the model what changed and
        adds a point only when the update introduced it or it is major. With
        ``force=False``,
        skips the LLM when a completed key insight already exists.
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
            active, retired = self._points_for_prompt(key_insight)
            first_run = not active and not retired
            previous_text = key_insight.last_proposal_text
            is_update = previous_text is not None and previous_text != proposal_text
            changed_at = key_insight.proposal_changed_at
            if previous_text is not None and proposal_input_hash(
                previous_text
            ) != proposal_input_hash(proposal_text):
                changed_at = timezone.now()
            with_history = editor_flow_enabled(review)
            if with_history:
                human = self._get_rhf_endorsed_human_reviews(
                    review.unified_document, active + retired, changed_at
                )
                retired_text = retired_points_history_text(retired)
            else:
                human = self._get_rhf_endorsed_human_reviews(review.unified_document)
                retired_text = retired_points_prompt_text(retired)
            system = get_proposal_key_insights_system_prompt(with_history=with_history)
            user = build_proposal_key_insights_user_prompt(
                proposal_text,
                rfp_context=rfp_context,
                ai_review_summary=ai_summary,
                human_reviews_text=human,
                current_points_text=current_points_prompt_text(active),
                retired_points_text=retired_text,
                proposal_changes_text=(
                    ""
                    if first_run
                    else proposal_changes_text(previous_text, proposal_text)
                ),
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
            output = parse_run_output(data, proposal_headings(proposal_text))
            filter_new_points(output, first_run=first_run, is_update=is_update)
            elapsed = time.monotonic() - t0

            with transaction.atomic():
                now = timezone.now()
                stored_facts = (
                    ProposalKeyInsight.objects.select_for_update()
                    .values_list("facts", flat=True)
                    .get(pk=key_insight.pk)
                )
                key_insight.tldr = output.tldr
                key_insight.summary_first = output.summary_first
                key_insight.summary_second = output.summary_second
                key_insight.facts = merge_facts(stored_facts, output.facts)
                key_insight.llm_model = llm.model_id
                key_insight.processing_time = elapsed
                key_insight.status = Status.COMPLETED
                key_insight.error_message = ""
                key_insight.last_run_at = now
                key_insight.rechecked_at = now
                key_insight.recheck_status = RecheckStatus.DONE
                key_insight.last_proposal_text = proposal_text
                key_insight.proposal_changed_at = changed_at
                key_insight.save(
                    update_fields=[
                        "tldr",
                        "summary_first",
                        "summary_second",
                        "facts",
                        "llm_model",
                        "processing_time",
                        "status",
                        "error_message",
                        "last_run_at",
                        "rechecked_at",
                        "recheck_status",
                        "last_proposal_text",
                        "proposal_changed_at",
                        "updated_date",
                    ]
                )
                stats = apply_run_output(key_insight, output, now)
                relist = set(stats.resolved_bounty_ids)
                # The first run's weaknesses wait for the automatic bounty.
                if not first_run and editor_flow_enabled(review):
                    joined = send_new_points_to_review(review, stats.new_weakness_ids)
                    if joined is not None:
                        relist.add(joined)
                for bounty_id in relist:
                    list_open_points_in_bounty_text(bounty_id)
                if editor_flow_enabled(review):
                    transaction.on_commit(lambda: _queue_auto_review_bounty(review.id))

        except Exception as e:
            logger.exception("Proposal key insights failed for review %s", review_id)
            key_insight.status = Status.FAILED
            key_insight.error_message = str(e)[:4000]
            key_insight.rechecked_at = timezone.now()
            key_insight.recheck_status = RecheckStatus.FAILED
            if key_insight.processing_time is None:
                key_insight.processing_time = time.monotonic() - t0
            key_insight.save(
                update_fields=[
                    "status",
                    "error_message",
                    "rechecked_at",
                    "recheck_status",
                    "processing_time",
                    "updated_date",
                ]
            )

        return key_insight
