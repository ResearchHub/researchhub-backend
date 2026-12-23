"""Everything the pool pages show, read together in a fixed number of queries."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from functools import cached_property

from django.db.models import F, FloatField, Min, Prefetch, Q, Sum
from django.db.models.functions import Cast

from purchase.models import Fundraise, Purchase, RscExchangeRate
from purchase.related_models.purchase_model import DECIMAL_FIELD
from topic_pool.models import (
    PoolQuestion,
    PoolRound,
    QuestionProposal,
    RoundMatch,
    TopicPool,
)
from topic_pool.services.match import CENT, Basis, basis_of, split
from user.models import User

# Suspended and spam accounts keep their money in the pot, but don't count.
COUNTED = Q(user__is_suspended=False, user__probable_spammer=False)


@dataclass
class Backer:
    user_id: int
    usd: Decimal
    rsc: Decimal
    first_at: datetime
    counts: bool


def usd_per_rsc() -> Decimal:
    return Decimal(str(RscExchangeRate.get_latest()))


def visible_questions(user: User | None):
    """Questions ``user`` may see: approved ones, their own, or all for moderators."""
    questions = PoolQuestion.objects.filter(grant__unified_document__is_removed=False)
    if user is not None and user.is_authenticated:
        if user.is_moderator_or_editor():
            return questions
        return questions.filter(
            Q(grant__unified_document__status="APPROVED", topic_pool__is_public=True)
            | Q(asked_by=user)
        )
    return questions.filter(
        grant__unified_document__status="APPROVED", topic_pool__is_public=True
    )


def backers_by_pot(
    pot_ids: Iterable[int], since: datetime | None = None
) -> dict[int, list[Backer]]:
    """One entry per person and pot, in the order they first gave."""
    rows = Purchase.objects.funding_pool_contributions().filter(
        object_id__in=list(pot_ids), user__is_removed=False
    )
    if since is not None:
        rows = rows.filter(created_date__gt=since)
    rows = (
        rows.annotate(rsc=Cast("amount", DECIMAL_FIELD), counted=COUNTED)
        .values("object_id", "user_id", "counted")
        .annotate(
            total_rsc=Sum("rsc"),
            total_usd=Sum(
                Cast("rsc", FloatField()) * F("rsc_usd_rate"),
                output_field=FloatField(),
            ),
            first_at=Min("created_date"),
        )
        .order_by("first_at", "user_id")
    )
    backers = defaultdict(list)
    for row in rows:
        backers[row["object_id"]].append(
            Backer(
                user_id=row["user_id"],
                usd=Decimal(str(row["total_usd"] or 0)).quantize(CENT),
                rsc=row["total_rsc"],
                first_at=row["first_at"],
                counts=row["counted"],
            )
        )
    return backers


@dataclass
class PoolState:
    """One topic pool with its open round, questions and backers."""

    pool: TopicPool
    questions: list[PoolQuestion]
    backers: dict[int, list[Backer]]
    rate: Decimal
    users: dict[int, User] = field(default_factory=dict)
    gifts: list[Backer] = field(default_factory=list)

    @cached_property
    def rounds(self) -> list[PoolRound]:
        return list(self.pool.rounds.all())

    @cached_property
    def open_round(self) -> PoolRound | None:
        return next((r for r in self.rounds if r.status == PoolRound.Status.OPEN), None)

    @cached_property
    def commitments(self) -> list:
        return list(self.open_round.commitments.all()) if self.open_round else []

    @cached_property
    def pot_usd(self) -> Decimal:
        return self.pool.pot.amount_holding * self.rate

    @cached_property
    def gifts_usd(self) -> Decimal:
        """This round's gifts at today's price, never more than the pot holds."""
        given = sum((gift.rsc for gift in self.gifts), Decimal(0)) * self.rate
        return min(given, self.pot_usd)

    @cached_property
    def round_usd(self) -> Decimal:
        committed = sum((c.amount_usd for c in self.commitments), Decimal(0))
        return (self.pot_usd + committed).quantize(CENT)

    def question_backers(self, question: PoolQuestion) -> list[Backer]:
        return self.backers.get(question.pot.id, [])

    def counted_backers(self, question: PoolQuestion) -> list[Backer]:
        return [b for b in self.question_backers(question) if b.counts]

    @cached_property
    def bases(self) -> dict[int, Basis]:
        return {
            question.id: basis_of(
                [b.usd for b in self.counted_backers(question)],
                self.pool.person_cap_usd,
            )
            for question in self.questions
        }

    @cached_property
    def weights(self) -> dict[int, Decimal]:
        """Weights of the questions sharing the open round."""
        return {
            question.id: self.bases[question.id].weight
            for question in self.questions
            if question.status == PoolQuestion.Status.IN_ROUND
        }

    @cached_property
    def estimates(self) -> dict[int, Decimal]:
        return split(self.round_usd, self.weights, self.pool.question_share_cap)

    def match_usd(self, question: PoolQuestion) -> Decimal:
        """What the pool adds: final once the round closed, else an estimate."""
        try:
            return question.match.amount_usd
        except RoundMatch.DoesNotExist:
            return self.estimates.get(question.id, Decimal(0))


def load_states(pools: Iterable[TopicPool], user: User | None) -> list[PoolState]:
    """Read ``pools`` with what ``user`` may see in them."""
    pools = list(pools)
    questions = list(
        visible_questions(user)
        .filter(topic_pool__in=pools)
        .select_related(
            "grant__funding_pool",
            "grant__unified_document",
            "asked_by__author_profile",
            "match__round",
        )
        .prefetch_related(
            "grant__unified_document__posts",
            "reviews__reviewer__author_profile",
            Prefetch(
                "proposals",
                queryset=QuestionProposal.objects.filter(
                    application__preregistration_post__unified_document__is_removed=False
                )
                .select_related(
                    "application__applicant__author_profile",
                    "application__preregistration_post__unified_document",
                )
                .prefetch_related(
                    Prefetch(
                        "application__preregistration_post__unified_document__fundraises",
                        queryset=Fundraise.objects.select_related("escrow"),
                    )
                )
                .order_by("id"),
            ),
        )
        .order_by("id")
    )
    backers = backers_by_pot(question.pot.id for question in questions)
    rate = usd_per_rsc()

    states = []
    for pool in pools:
        state = PoolState(
            pool=pool,
            questions=[q for q in questions if q.topic_pool_id == pool.id],
            backers=backers,
            rate=rate,
        )
        closed = [r.closed_at for r in state.rounds if r.closed_at]
        state.gifts = backers_by_pot(
            [pool.pot.id], since=max(closed) if closed else None
        ).get(pool.pot.id, [])
        states.append(state)

    user_ids = {b.user_id for people in backers.values() for b in people}
    user_ids |= {b.user_id for state in states for b in state.gifts}
    users = User.objects.select_related("author_profile").in_bulk(user_ids)
    for state in states:
        state.users = users
    return states


def pools_for_reading(user: User | None):
    pools = TopicPool.objects.select_related(
        "grant__funding_pool", "lead__author_profile"
    ).prefetch_related(
        Prefetch("rounds", queryset=PoolRound.objects.prefetch_related("commitments"))
    )
    if user is None or not user.is_authenticated or not user.is_moderator_or_editor():
        pools = pools.filter(is_public=True)
    return pools.order_by("id")
