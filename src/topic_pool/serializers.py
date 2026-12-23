from decimal import Decimal

from rest_framework import serializers

from purchase.models import Grant
from topic_pool.models import PoolQuestion, PoolRound, QuestionReview, TopicPool
from topic_pool.services.pool_state import Backer, PoolState
from topic_pool.services.round_close_service import RoundPlan
from user.models import User

PEOPLE_SHOWN = 12
OPEN_CALLS_SHOWN = 3


def person(user: User) -> dict:
    """A name and a face. ``id`` is the author profile's, which profiles link by."""
    author = user.author_profile
    image = author.profile_image
    return {
        "id": author.id,
        "first_name": author.first_name or user.first_name,
        "last_name": author.last_name or user.last_name,
        "profile_image": image.url if image else None,
        "headline": author.headline,
    }


class AskQuestionSerializer(serializers.Serializer):
    title = serializers.CharField(min_length=10, max_length=200)
    detail = serializers.CharField(max_length=2000, required=False, allow_blank=True)
    pool = serializers.SlugField()


class GiveSerializer(serializers.Serializer):
    amount_usd = serializers.DecimalField(
        max_digits=8, decimal_places=2, min_value=1, max_value=100_000
    )
    use_credits = serializers.BooleanField(default=True)
    monthly = serializers.BooleanField(default=False)

    def validate_monthly(self, monthly):
        if monthly:
            raise serializers.ValidationError("Monthly gifts are not available yet")
        return monthly


class ReviewSerializer(serializers.Serializer):
    verdict = serializers.ChoiceField(choices=QuestionReview.Verdict.choices)
    note = serializers.CharField(max_length=2000)
    how = serializers.CharField(max_length=1000, required=False, allow_blank=True)
    yes_if = serializers.CharField(max_length=1000, required=False, allow_blank=True)
    no_if = serializers.CharField(max_length=1000, required=False, allow_blank=True)


class ProposeSerializer(serializers.Serializer):
    title = serializers.CharField(min_length=10, max_length=140)
    plan = serializers.CharField(min_length=50, max_length=10_000)
    price_usd = serializers.DecimalField(
        max_digits=9, decimal_places=2, min_value=1, max_value=1_000_000
    )
    months = serializers.IntegerField(min_value=1, max_value=60)


class AwardSerializer(serializers.Serializer):
    proposal_id = serializers.IntegerField()


class CloseRoundSerializer(serializers.Serializer):
    fingerprint = serializers.CharField()
    early = serializers.BooleanField(default=False)


class RewordSerializer(serializers.Serializer):
    title = serializers.CharField(min_length=10, max_length=200)


class _StateSerializer(serializers.Serializer):
    """Reads from the ``PoolState`` of the pool being serialized."""

    def _state(self, pool_id: int) -> PoolState:
        return self.context["states"][pool_id]

    @property
    def _viewer(self) -> User | None:
        user = self.context["request"].user
        return user if user.is_authenticated else None

    def _people(self, state: PoolState, backers: list[Backer]) -> list[dict]:
        return [
            {
                **person(state.users[backer.user_id]),
                "pledged_usd": float(backer.usd),
                "is_viewer": self._is_viewer(backer),
            }
            for backer in backers
            if backer.user_id in state.users
        ]

    def _is_viewer(self, backer: Backer) -> bool:
        return self._viewer is not None and backer.user_id == self._viewer.id

    def _sources(self, state: PoolState) -> list[dict]:
        sources = [
            {
                "kind": commitment.kind,
                "label": commitment.label,
                "about": commitment.about,
                "usd": float(commitment.amount_usd),
                "image_url": commitment.image_url or None,
                "people": {"count": 0, "sample": []},
            }
            for commitment in state.commitments
        ]
        count = len(state.gifts)
        if count:
            sources.append(
                {
                    "kind": "GIFTS",
                    "label": "One-off gifts",
                    "about": (
                        f"{count} {'person' if count == 1 else 'people'} "
                        "gave to the whole topic."
                    ),
                    "usd": round(float(state.gifts_usd), 2),
                    "image_url": None,
                    "people": {
                        "count": count,
                        "sample": self._people(state, state.gifts[:PEOPLE_SHOWN]),
                    },
                }
            )
        carried = state.pot_usd - state.gifts_usd
        if carried >= 1:
            sources.append(
                {
                    "kind": "CARRIED_OVER",
                    "label": "Left from last round",
                    "about": "Money the last round did not use.",
                    "usd": round(float(carried), 2),
                    "image_url": None,
                    "people": {"count": 0, "sample": []},
                }
            )
        return sources


class PoolQuestionSerializer(_StateSerializer):
    """A question as the pool pages show it."""

    def to_representation(self, question: PoolQuestion) -> dict:
        state = self._state(question.topic_pool_id)
        document = question.grant.unified_document
        post = next(iter(document.posts.all()))
        basis = state.bases[question.id]
        image = question.image_url or state.pool.image_url
        return {
            "id": question.id,
            "slug": question.slug,
            "title": post.title,
            "detail": question.detail,
            "status": question.status,
            "awaiting_approval": not document.is_approved,
            "funding_pool_id": question.pot.id,
            "pool": self._pool(state, question),
            "created_by": person(question.asked_by) if question.asked_by else None,
            "signal": question.signal,
            "image_url": image,
            "share_image_url": image,
            "share_text": self._share_text(state, question, post.title),
            "backers": self._backers(state, question),
            "pledged_usd": float(
                sum((b.usd for b in state.question_backers(question)), Decimal(0))
            ),
            "match_usd": float(state.match_usd(question)),
            "match_share": self._share(state, question),
            "match_basis": {
                "root_sum": float(basis.root_sum),
                "counted_usd": float(basis.counted_usd),
                "others_weight": float(
                    sum(
                        (w for key, w in state.weights.items() if key != question.id),
                        Decimal(0),
                    )
                ),
                "person_cap_usd": float(state.pool.person_cap_usd),
                "max_usd": float(state.round_usd * state.pool.question_share_cap),
            },
            "proposals": self._proposals(state, question),
            "takes_proposals": question.takes_proposals,
            "rolled_over_from": question.rolled_over_from,
            "review": self._review(question),
            "prediction": None,
            "check": self._check(question),
            "guesses": {"yes": 0, "no": 0},
            "studies": self._studies(question),
            "viewer": self._viewer_part(state, question),
        }

    def _pool(self, state: PoolState, question: PoolQuestion) -> dict:
        match = getattr(question, "match", None)
        shown = match.round if match else state.open_round
        return {
            "slug": state.pool.slug,
            "name": state.pool.name,
            "round_number": shown.number if shown else None,
            "round_usd": float(state.round_usd),
            "closes_on": shown.closes_on.isoformat() if shown else None,
            "sources": self._sources(state),
        }

    def _share(self, state: PoolState, question: PoolQuestion) -> float:
        if match := getattr(question, "match", None):
            return float(match.share)
        if not state.round_usd:
            return 0.0
        return float(state.match_usd(question) / state.round_usd)

    def _backers(self, state: PoolState, question: PoolQuestion) -> dict:
        backers = state.counted_backers(question)
        shown = backers[:PEOPLE_SHOWN]
        mine = next((b for b in backers if self._is_viewer(b)), None)
        if mine and mine not in shown:
            shown = [mine, *shown[:-1]]
        return {
            "count": len(backers),
            "needed": state.pool.backers_needed,
            "people": self._people(state, shown),
        }

    def _share_text(self, state: PoolState, question: PoolQuestion, title: str) -> str:
        left = state.pool.backers_needed - len(state.counted_backers(question))
        if question.status != PoolQuestion.Status.GATHERING or left <= 0:
            return (
                f"{title}\n\nThe more people back this question, "
                "the more money goes to the study."
            )
        people = f"{left} more {'person' if left == 1 else 'people'}"
        if self._viewer and question.asked_by_id == self._viewer.id:
            return (
                f"{title}\n\nI asked science. If {people} back it, ResearchHub can "
                "help pay for the study. Will you be one?"
            )
        return (
            f"{title}\n\nIf {people} back it, ResearchHub can help pay for the study."
        )

    @staticmethod
    def _review(question: PoolQuestion) -> dict | None:
        reviews = list(question.reviews.all())
        if not reviews:
            return None
        latest = reviews[-1]
        return {
            "reviewer": person(latest.reviewer),
            "verdict": latest.verdict,
            "note": latest.note,
        }

    @staticmethod
    def _check(question: PoolQuestion) -> dict | None:
        if not question.check_how:
            return None
        return {
            "how": question.check_how,
            "yes_if": question.check_yes_if,
            "no_if": question.check_no_if,
        }

    def _proposals(self, state: PoolState, question: PoolQuestion) -> list[dict]:
        """Offers not picked yet: approved ones, the viewer's own, or all for staff."""
        viewer = self._viewer
        sees_all = viewer is not None and viewer.is_moderator_or_editor()
        proposals = []
        for proposal in question.proposals.all():
            author = proposal.application.applicant
            post = proposal.application.preregistration_post
            document = post.unified_document
            mine = viewer is not None and author.id == viewer.id
            if proposal.picked_on or not (document.is_approved or mine or sees_all):
                continue
            proposals.append(
                {
                    "id": proposal.id,
                    "author": person(author),
                    "title": post.title,
                    "plan": proposal.plan,
                    "price_usd": float(proposal.price_usd),
                    "months": proposal.months,
                    "raised_usd": self._raised_usd(state, document),
                    "is_viewer": mine,
                    "awaiting_approval": not document.is_approved,
                    "href": f"/proposal/{post.id}/{post.slug}",
                }
            )
        return proposals

    @staticmethod
    def _raised_usd(state: PoolState, document) -> float:
        """Given to the proposal itself, at today's price."""
        rsc = sum(
            (
                fundraise.escrow.amount_holding + fundraise.escrow.amount_paid
                for fundraise in document.fundraises.all()
                if fundraise.escrow
            ),
            Decimal(0),
        )
        return round(float(rsc * state.rate), 2)

    @staticmethod
    def _studies(question: PoolQuestion) -> list[dict]:
        return [
            {
                "id": study.id,
                "author": person(study.application.applicant),
                "title": study.application.preregistration_post.title,
                "price_usd": float(study.price_usd),
                "months": study.months,
                "payments": [
                    {
                        "milestone": milestone,
                        "usd": round(float(study.price_usd * part), 2),
                        # Only the first part is paid so far.
                        "paid_on": study.picked_on.isoformat() if index == 0 else None,
                    }
                    for index, (milestone, part) in enumerate(study.MILESTONES)
                ],
                "result": None,
            }
            for study in question.proposals.all()
            if study.picked_on
        ]

    def _viewer_part(self, state: PoolState, question: PoolQuestion) -> dict:
        mine = next(
            (b for b in state.question_backers(question) if self._is_viewer(b)), None
        )
        return {
            "is_author": bool(self._viewer and question.asked_by_id == self._viewer.id),
            "pledged_usd": float(mine.usd) if mine else 0.0,
            "guess": None,
        }


class PoolBackerSerializer(_StateSerializer):
    """One person behind a question."""

    def to_representation(self, backer: Backer) -> dict:
        return self._people(self.context["state"], [backer])[0]


class TopicPoolSerializer(_StateSerializer):
    """A topic pool with its rounds and every question the viewer may see."""

    def to_representation(self, pool: TopicPool) -> dict:
        state = self._state(pool.id)
        current = state.open_round
        mine = next((g for g in state.gifts if self._is_viewer(g)), None)
        return {
            "id": pool.id,
            "slug": pool.slug,
            "name": pool.name,
            "tagline": pool.tagline,
            "about": pool.about,
            "image_url": pool.image_url,
            "hero_image_url": pool.hero_image_url or pool.image_url,
            "funding_pool_id": pool.pot.id,
            "lead": (
                {"person": person(pool.lead), "agreed": True} if pool.lead else None
            ),
            "round": {
                "number": current.number if current else None,
                "total_usd": float(state.round_usd),
                "closes_on": current.closes_on.isoformat() if current else None,
            },
            "rounds": [self._round(state, pool_round) for pool_round in state.rounds],
            "sources": self._sources(state),
            "questions": PoolQuestionSerializer(
                state.questions, many=True, context=self.context
            ).data,
            "open_calls": self._open_calls(pool),
            "predictions": None,
            "viewer": {
                "given_usd": float(mine.usd) if mine else 0.0,
                "monthly_usd": 0.0,
            },
        }

    @staticmethod
    def _round(state: PoolState, pool_round: PoolRound) -> dict:
        if pool_round.status == PoolRound.Status.OPEN:
            total = float(state.round_usd)
        elif pool_round.total_usd is not None:
            total = float(pool_round.total_usd)
        else:
            total = None
        return {
            "number": pool_round.number,
            "status": pool_round.status,
            "opens_on": pool_round.opens_on.isoformat(),
            "closes_on": pool_round.closes_on.isoformat(),
            "total_usd": total,
        }

    @staticmethod
    def _open_calls(pool: TopicPool) -> list[dict]:
        if pool.hub_id is None:
            return []
        grants = (
            Grant.objects.rfps()
            .filter(
                status=Grant.OPEN,
                unified_document__hubs=pool.hub_id,
                unified_document__is_removed=False,
                unified_document__is_public=True,
            )
            .prefetch_related("unified_document__posts")
            .order_by("-created_date")[: OPEN_CALLS_SHOWN * 2]
        )
        calls = []
        for grant in grants:
            post = grant.unified_document.posts.first()
            if post is None or grant.is_expired():
                continue
            calls.append(
                {
                    "title": grant.short_title or post.title,
                    "detail": f"${grant.amount:,.0f} from {grant.organization}"
                    if grant.organization
                    else f"${grant.amount:,.0f}",
                    "href": f"/grant/{post.id}/{post.slug}",
                    "image_url": post.get_image_url() or pool.image_url,
                }
            )
        return calls[:OPEN_CALLS_SHOWN]


class RoundPlanSerializer(serializers.Serializer):
    """What closing a round would pay, for the moderator who checks it first."""

    def to_representation(self, plan: RoundPlan) -> dict:
        state = plan.state
        return {
            "round": {
                "number": plan.round.number,
                "closes_on": plan.round.closes_on.isoformat(),
                "total_usd": float(state.round_usd),
            },
            "fingerprint": plan.fingerprint,
            "paid_usd": float(plan.total_usd),
            "left_over_usd": float(state.round_usd - plan.total_usd),
            "questions": [
                {
                    "slug": question.slug,
                    "title": question.grant.unified_document.get_display_title(),
                    "amount_usd": float(plan.amounts_usd[question.id]),
                    "backers": [
                        self._backer(state, backer)
                        for backer in state.question_backers(question)
                    ],
                }
                for question in plan.questions
            ],
            "commitments": [
                {
                    "label": commitment.label,
                    "promised_usd": float(commitment.amount_usd),
                    "pays_usd": round(float(rsc * state.rate), 2),
                    "pays_rsc": round(float(rsc), 2),
                }
                for commitment in state.commitments
                for rsc in [plan.commitments_rsc.get(commitment.id, Decimal(0))]
            ],
        }

    @staticmethod
    def _backer(state: PoolState, backer: Backer) -> dict:
        user = state.users[backer.user_id]
        return {
            **person(user),
            "pledged_usd": float(backer.usd),
            "counts": backer.counts,
            "joined": user.created_date.date().isoformat(),
            "first_backed": backer.first_at.date().isoformat(),
        }
