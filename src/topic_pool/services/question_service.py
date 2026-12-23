from decimal import ROUND_UP, Decimal

from django.db import transaction
from django.utils.crypto import get_random_string
from django.utils.text import slugify

from purchase.models import FundingPool, Grant, Purchase
from purchase.related_models.constants.currency import RSC
from purchase.services.funding_pool_refund_service import FundingPoolRefundService
from purchase.services.funding_pool_service import FundingPoolService
from topic_pool.models import PoolQuestion, QuestionReview, TopicPool
from topic_pool.services.pool_state import backers_by_pot, usd_per_rsc
from topic_pool.services.question_update_service import Update
from topic_pool.services.topic_pool_service import TopicPoolService
from topic_pool.tasks import queue_question_update
from user.models import User
from user.services.risk_score_service import RiskScoreService

RSC_QUANTUM = Decimal("0.0000000001")
SLUG_LENGTH = 80

Status = PoolQuestion.Status
Verdict = QuestionReview.Verdict


class QuestionService:
    """Ask, back, review and reword questions in a topic pool."""

    def __init__(
        self,
        topic_pool_service: TopicPoolService | None = None,
        funding_pool_service: FundingPoolService | None = None,
        refund_service: FundingPoolRefundService | None = None,
        risk_score_service: RiskScoreService | None = None,
    ) -> None:
        self._topic_pools = topic_pool_service or TopicPoolService()
        self._funding_pools = funding_pool_service or FundingPoolService()
        self._refunds = refund_service or FundingPoolRefundService()
        self._risk_scores = risk_score_service or RiskScoreService()

    @transaction.atomic
    def ask(
        self, user: User, pool: TopicPool, *, title: str, detail: str = ""
    ) -> PoolQuestion:
        """Put a question to the pool. It waits for a moderator unless the asker
        is trusted, like every other post."""
        slug = self._slug_for(title)
        grant = self._topic_pools.create_pot(
            kind=Grant.Kind.POOL_QUESTION,
            title=title,
            text=detail,
            slug=slug,
            author=user,
            document_status=self._risk_scores.initial_work_status(user),
        )
        return PoolQuestion.objects.create(
            topic_pool=pool, grant=grant, slug=slug, detail=detail, asked_by=user
        )

    def give(
        self, user: User, pot: FundingPool, amount_usd: Decimal, use_credits: bool
    ) -> Purchase:
        """Give dollars' worth of RSC to a question or a whole topic.

        The fee is added on top. Raises ValueError when the pot takes no money or
        the balance is short.
        """
        rsc = (amount_usd / usd_per_rsc()).quantize(RSC_QUANTUM, rounding=ROUND_UP)
        return self._funding_pools.create_contribution(
            user, pot, rsc, currency=RSC, use_credits=use_credits
        )

    @transaction.atomic
    def check_backers(self, question_id: int) -> None:
        """Send a question to a reviewer once enough people back it.

        Called with the pot locked, by the contribution that changed it.
        """
        question = (
            PoolQuestion.objects.select_for_update(of=("self",))
            .select_related("topic_pool", "grant__funding_pool")
            .get(id=question_id)
        )
        if question.status != Status.GATHERING:
            return
        backers = backers_by_pot([question.pot.id]).get(question.pot.id, [])
        counted = sum(backer.counts for backer in backers)
        if counted < question.topic_pool.backers_needed:
            return
        self._set_status(question, Status.IN_REVIEW)
        queue_question_update(question, Update.ENOUGH_BACKERS, backers=counted)

    @transaction.atomic
    def review(
        self,
        question: PoolQuestion,
        reviewer: User,
        *,
        verdict: str,
        note: str,
        check: dict[str, str] | None = None,
    ) -> PoolQuestion:
        """Record whether a study could answer the question, and act on it.

        Declining closes the question and gives everyone their money back.
        """
        question = self._lock(question)
        if question.status != Status.IN_REVIEW:
            raise ValueError("This question is not waiting for a review")
        if question.asked_by_id == reviewer.id:
            raise ValueError("You can't review your own question")

        QuestionReview.objects.create(
            question=question, reviewer=reviewer, verdict=verdict, note=note
        )
        if verdict == Verdict.APPROVED:
            for name, value in (check or {}).items():
                setattr(question, f"check_{name}", value)
            question.save()
            self._set_status(question, Status.IN_ROUND)
            queue_question_update(question, Update.APPROVED)
        elif verdict == Verdict.NEEDS_REWORDING:
            self._set_status(question, Status.NEEDS_REWORDING)
            queue_question_update(question, Update.NEEDS_REWORDING, note=note)
        else:
            self._set_status(question, Status.DECLINED)
            self._close_and_refund(question, reviewer)
            queue_question_update(question, Update.DECLINED, note=note)
        return question

    @transaction.atomic
    def reword(self, question: PoolQuestion, title: str) -> PoolQuestion:
        """Change the wording a reviewer sent back, and return it to review."""
        question = self._lock(question)
        if question.status != Status.NEEDS_REWORDING:
            raise ValueError("This question does not need a new wording")
        post = question.grant.unified_document.posts.get()
        post.title = title
        post.save(update_fields=["title", "updated_date"])
        self._set_status(question, Status.IN_REVIEW)
        queue_question_update(question, Update.REWORDED)
        return question

    def _close_and_refund(self, question: PoolQuestion, closed_by: User) -> None:
        question.grant.status = Grant.CLOSED
        question.grant.save(update_fields=["status", "updated_date"])
        if not self._refunds.build_plan(question.pot).is_empty:
            self._refunds.refund(question.pot, refunded_by=closed_by)

    @staticmethod
    def _lock(question: PoolQuestion) -> PoolQuestion:
        """Lock the pot before the question, in the order contributions do."""
        FundingPool.objects.select_for_update().get(grant_id=question.grant_id)
        return (
            PoolQuestion.objects.select_for_update(of=("self",))
            .select_related("topic_pool", "grant__funding_pool")
            .get(id=question.id)
        )

    @staticmethod
    def _set_status(question: PoolQuestion, status: str) -> None:
        question.status = status
        question.save(update_fields=["status", "updated_date"])

    @staticmethod
    def _slug_for(title: str) -> str:
        base = slugify(title)[:SLUG_LENGTH].strip("-") or "question"
        if not PoolQuestion.objects.filter(slug=base).exists():
            return base
        suffix = get_random_string(6, "abcdefghijkmnpqrstuvwxyz23456789")
        return f"{base}-{suffix}"
