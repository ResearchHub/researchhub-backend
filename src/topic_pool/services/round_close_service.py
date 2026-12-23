import hashlib
from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_DOWN, Decimal

from django.db import transaction
from django.utils import timezone

from purchase.models import FundingPool, Grant
from purchase.services.funding_pool_service import FundingPoolService
from topic_pool.models import (
    PoolQuestion,
    PoolRound,
    RoundCommitment,
    RoundMatch,
    TopicPool,
)
from topic_pool.services.pool_state import PoolState, load_states
from topic_pool.services.question_update_service import Update
from topic_pool.tasks import queue_question_update
from user.models import User

RSC_QUANTUM = Decimal("0.0000000001")
CARRIED_OVER = (
    PoolQuestion.Status.GATHERING,
    PoolQuestion.Status.IN_REVIEW,
    PoolQuestion.Status.NEEDS_REWORDING,
)


@dataclass
class RoundPlan:
    """What closing the open round would do."""

    state: PoolState
    round: PoolRound
    amounts_usd: dict[int, Decimal]
    amounts_rsc: dict[int, Decimal]
    from_pot_rsc: Decimal
    commitments_rsc: dict[int, Decimal]

    @property
    def questions(self) -> list[PoolQuestion]:
        return [q for q in self.state.questions if q.id in self.amounts_usd]

    @property
    def total_usd(self) -> Decimal:
        return sum(self.amounts_usd.values(), Decimal(0))

    @property
    def fingerprint(self) -> str:
        """Changes with who backs what, but not with the RSC price.

        Closing asks for it, so the split paid is the one a person looked at.
        """
        backing = [
            (question.id, backer.user_id, str(backer.usd), backer.counts)
            for question in self.questions
            for backer in self.state.question_backers(question)
        ]
        promised = [(c.id, str(c.amount_usd)) for c in self.state.commitments]
        text = repr((self.round.id, backing, promised))
        return hashlib.sha256(text.encode()).hexdigest()[:16]


class RoundCloseService:
    """Split a round's money between its questions, and open the next round."""

    def __init__(self, funding_pool_service: FundingPoolService | None = None) -> None:
        self._funding_pools = funding_pool_service or FundingPoolService()

    def plan(self, pool: TopicPool, moderator: User) -> RoundPlan:
        """Work out the split. Changes nothing."""
        state = load_states([pool], moderator)[0]
        if state.open_round is None:
            raise ValueError("This pool has no open round")
        amounts_usd = state.estimates
        amounts_rsc = {
            key: (usd / state.rate).quantize(RSC_QUANTUM, rounding=ROUND_DOWN)
            for key, usd in amounts_usd.items()
        }
        needed = sum(amounts_rsc.values(), Decimal(0))
        from_pot = min(pool.pot.amount_holding, needed)
        return RoundPlan(
            state=state,
            round=state.open_round,
            amounts_usd=amounts_usd,
            amounts_rsc=amounts_rsc,
            from_pot_rsc=from_pot,
            commitments_rsc=self._share_of_commitments(
                state.commitments, needed - from_pot
            ),
        )

    @transaction.atomic
    def close(
        self,
        pool: TopicPool,
        moderator: User,
        *,
        fingerprint: str,
        early: bool = False,
    ) -> PoolRound:
        """Pay the round out to its questions and open the next one.

        Money given to the topic goes first, then the commitments in proportion,
        each paid now from its giver's RSC. The matches move into the questions'
        own pots. Nothing changes if any part fails.
        """
        pool = self._lock(pool)
        plan = self.plan(pool, moderator)
        pool_round = plan.round
        if pool_round.closes_on > timezone.now().date() and not early:
            raise ValueError(f"This round closes on {pool_round.closes_on}")
        if fingerprint != plan.fingerprint:
            raise ValueError("The round changed since you looked. Check it again.")

        self._collect(pool, plan)
        for question in plan.questions:
            self._pay(plan, question)
        self._finish(plan, moderator)
        return self._open_next(pool, pool_round)

    @staticmethod
    def _lock(pool: TopicPool) -> TopicPool:
        """Hold every pot in the pool, so nobody backs a question meanwhile."""
        grants = [
            pool.grant_id,
            *pool.questions.order_by("id").values_list("grant_id", flat=True),
        ]
        list(
            FundingPool.objects.select_for_update()
            .filter(grant_id__in=grants)
            .order_by("id")
        )
        return TopicPool.objects.select_related("grant__funding_pool").get(id=pool.id)

    @staticmethod
    def _share_of_commitments(
        commitments: list[RoundCommitment], needed: Decimal
    ) -> dict[int, Decimal]:
        promised = sum((c.amount_usd for c in commitments), Decimal(0))
        if needed <= 0 or not promised:
            return {}
        shares = {
            c.id: (needed * c.amount_usd / promised).quantize(
                RSC_QUANTUM, rounding=ROUND_DOWN
            )
            for c in commitments
        }
        # What rounding dropped, so the pot gets exactly what is needed.
        shares[commitments[-1].id] += needed - sum(shares.values())
        return {key: rsc for key, rsc in shares.items() if rsc > 0}

    def _collect(self, pool: TopicPool, plan: RoundPlan) -> None:
        for commitment in plan.state.commitments:
            rsc = plan.commitments_rsc.get(commitment.id)
            if rsc is None:
                continue
            try:
                self._funding_pools.create_contribution(
                    commitment.giver, pool.pot, rsc, use_credits=False
                )
            except ValueError as error:
                raise ValueError(f"{commitment.label}: {error}") from error

        needed = sum(plan.amounts_rsc.values(), Decimal(0))
        pot = FundingPool.objects.get(id=pool.pot.id)
        if needed > pot.amount_holding:
            raise ValueError("The pool holds less than its questions would get")
        pot.amount_holding -= needed
        pot.amount_distributed += needed
        pot.save(update_fields=["amount_holding", "amount_distributed", "updated_date"])

    @staticmethod
    def _pay(plan: RoundPlan, question: PoolQuestion) -> None:
        usd, rsc = plan.amounts_usd[question.id], plan.amounts_rsc[question.id]
        backers = plan.state.counted_backers(question)
        RoundMatch.objects.create(
            round=plan.round,
            question=question,
            backers=len(backers),
            share=usd / plan.state.round_usd if plan.state.round_usd else 0,
            amount_usd=usd,
            amount_rsc=rsc,
        )
        pot = FundingPool.objects.get(id=question.pot.id)
        pot.amount_holding += rsc
        pot.amount_matched += rsc
        pot.save(update_fields=["amount_holding", "amount_matched", "updated_date"])

        # The pot stays open to pay studies, but takes no more pledges.
        Grant.objects.filter(id=question.grant_id).update(status=Grant.CLOSED)
        question.status = PoolQuestion.Status.PAID
        question.save(update_fields=["status", "updated_date"])

        pledged = sum(
            (b.usd for b in plan.state.question_backers(question)), Decimal(0)
        )
        queue_question_update(
            question,
            Update.ROUND_PAID,
            backers=len(backers),
            pledged=f"{pledged:,.0f}",
            match=f"{usd:,.0f}",
            total=f"{pledged + usd:,.0f}",
        )

    @staticmethod
    def _finish(plan: RoundPlan, moderator: User) -> None:
        pool_round = plan.round
        for question in plan.state.questions:
            if question.status not in CARRIED_OVER:
                continue
            question.rolled_over_from = pool_round.number
            question.save(update_fields=["rolled_over_from", "updated_date"])
            if question.grant.unified_document.is_approved:
                queue_question_update(question, Update.ROLLED_OVER)

        pool_round.status = PoolRound.Status.PAID
        pool_round.total_usd = plan.total_usd
        pool_round.rsc_usd_rate = float(plan.state.rate)
        pool_round.closed_at = timezone.now()
        pool_round.closed_by = moderator
        pool_round.save()

    @staticmethod
    def _open_next(pool: TopicPool, closed: PoolRound) -> PoolRound:
        """Open the round planned next, or one as long as the last."""
        opens_on = closed.closes_on + timedelta(days=1)
        following, _ = PoolRound.objects.get_or_create(
            topic_pool=pool,
            number=closed.number + 1,
            defaults={
                "opens_on": opens_on,
                "closes_on": opens_on + (closed.closes_on - closed.opens_on),
            },
        )
        following.status = PoolRound.Status.OPEN
        following.save(update_fields=["status", "updated_date"])
        return following
