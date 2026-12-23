from decimal import ROUND_DOWN, Decimal

from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify

from purchase.models import FundingPool, Fundraise, GrantApplication
from purchase.services.funding_pool_service import FundingPoolService
from purchase.services.fundraise_service import FundraiseService
from researchhub.settings import TESTING
from researchhub_document.models import ResearchhubPost, ResearchhubUnifiedDocument
from researchhub_document.related_models.constants.document_type import PREREGISTRATION
from researchhub_document.services.journey_service import JourneyService
from topic_pool.models import PoolQuestion, QuestionProposal
from topic_pool.services.match import CENT
from topic_pool.services.pool_state import usd_per_rsc
from topic_pool.services.question_update_service import Update
from topic_pool.tasks import queue_question_update
from user.models import User
from user.services.risk_score_service import RiskScoreService

RSC_QUANTUM = Decimal("0.0000000001")

Status = PoolQuestion.Status


class ProposalService:
    """Propose a study for a question, and pay the ones staff pick."""

    def __init__(
        self,
        fundraise_service: FundraiseService | None = None,
        funding_pool_service: FundingPoolService | None = None,
        risk_score_service: RiskScoreService | None = None,
        journey_service: JourneyService | None = None,
    ) -> None:
        self._fundraises = fundraise_service or FundraiseService()
        self._funding_pools = funding_pool_service or FundingPoolService()
        self._risk_scores = risk_score_service or RiskScoreService()
        self._journeys = journey_service or JourneyService()

    @transaction.atomic
    def propose(
        self,
        user: User,
        question: PoolQuestion,
        *,
        title: str,
        plan: str,
        price_usd: Decimal,
        months: int,
    ) -> QuestionProposal:
        """Offer a study. It is an ordinary proposal with its own fundraise, so it
        waits for a moderator unless the author is trusted."""
        if not question.takes_proposals:
            raise ValueError("This question does not take proposals now")
        if not question.grant.unified_document.is_approved:
            raise ValueError("This question is not public yet")

        document = ResearchhubUnifiedDocument.objects.create(
            document_type=PREREGISTRATION,
            status=self._risk_scores.initial_work_status(user),
        )
        post = ResearchhubPost.objects.create(
            created_by=user,
            document_type=PREREGISTRATION,
            title=title,
            slug=slugify(title),
            renderable_text=plan,
            unified_document=document,
        )
        post.reset_post_authors([user.author_profile.id])
        if not TESTING:
            post.discussion_src.save(
                f"RH-POST-{PREREGISTRATION}-USER-{user.id}.txt",
                ContentFile(plan.encode()),
            )
        self._journeys.ensure_approved_preregistration_has_journey(post)

        fundraise = self._fundraises.create_fundraise_with_escrow(
            user=user, unified_document=document, goal_amount=price_usd
        )
        # Studies are picked when a round closes, which can be months away.
        fundraise.end_date = None
        fundraise.save(update_fields=["end_date", "updated_date"])

        application = GrantApplication.objects.create(
            grant=question.grant, preregistration_post=post, applicant=user
        )
        return QuestionProposal.objects.create(
            question=question,
            application=application,
            plan=plan,
            price_usd=price_usd,
            months=months,
        )

    @transaction.atomic
    def award(self, proposal: QuestionProposal, staff: User) -> QuestionProposal:
        """Pick a study and pay its first part. The rest stays in the question's pot."""
        # A fundraise is locked before the pot, as when one closes.
        fundraise = self._fundraise_of(proposal)
        Fundraise.objects.select_for_update().get(id=fundraise.id)
        pot = FundingPool.objects.select_for_update().get(
            grant_id=proposal.question.grant_id
        )
        question = PoolQuestion.objects.select_for_update().get(id=proposal.question_id)
        proposal.refresh_from_db()

        if question.status not in (Status.PAID, Status.STUDYING):
            raise ValueError("Studies are picked after the round closes")
        if proposal.picked_on:
            raise ValueError("This study is already picked")
        author = proposal.application.applicant
        if author.id == staff.id:
            raise ValueError("You can't pick your own study")

        rate = usd_per_rsc()
        available = self.available_usd(question, pot, rate)
        if proposal.price_usd > available:
            raise ValueError(
                f"The question has ${available:,.2f} left, "
                f"and this study costs ${proposal.price_usd:,.2f}"
            )

        first_usd = (proposal.price_usd * QuestionProposal.FIRST_PART).quantize(CENT)
        self._funding_pools.distribute(
            pot,
            # Shown as the proposal's funder; ``picked_by`` keeps who decided.
            User.objects.get_community_account(),
            (first_usd / rate).quantize(RSC_QUANTUM, rounding=ROUND_DOWN),
            proposal.application_id,
        )
        self._fundraises.complete_fundraise(fundraise)

        proposal.picked_on = timezone.now().date()
        proposal.picked_by = staff
        proposal.first_payment_usd = first_usd
        proposal.save()
        question.status = Status.STUDYING
        question.save(update_fields=["status", "updated_date"])
        queue_question_update(
            question,
            Update.STUDY_PICKED,
            study=proposal.application.preregistration_post.title,
            author=author.public_full_name,
            price=f"{proposal.price_usd:,.0f}",
            months=proposal.months,
        )
        return proposal

    @staticmethod
    def available_usd(question: PoolQuestion, pot: FundingPool, rate: Decimal):
        """What the pot holds, less what studies already picked are still owed."""
        owed = sum(
            (
                study.price_usd - study.first_payment_usd
                for study in question.proposals.filter(picked_on__isnull=False)
            ),
            Decimal(0),
        )
        return (pot.amount_holding * rate - owed).quantize(CENT, rounding=ROUND_DOWN)

    @staticmethod
    def _fundraise_of(proposal: QuestionProposal) -> Fundraise:
        document_id = proposal.application.preregistration_post.unified_document_id
        return Fundraise.objects.filter(unified_document_id=document_id).latest(
            "created_date"
        )
