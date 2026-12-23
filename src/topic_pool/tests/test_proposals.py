from decimal import Decimal
from unittest.mock import patch

from django.utils import timezone

from purchase.models import Fundraise, GrantApplication
from purchase.services.fundraise_service import FundraiseService
from purchase.tasks import complete_eligible_fundraises
from researchhub_document.models import ResearchhubPost, ResearchhubUnifiedDocument
from researchhub_document.serializers.researchhub_post_serializer import (
    ResearchhubPostSerializer,
)
from topic_pool.models import PoolQuestion, QuestionProposal
from topic_pool.services.question_update_service import Update
from topic_pool.tests.helpers import TopicPoolTestCase
from user.constants.risk_score_constants import TRUSTED_THRESHOLD
from user.related_models.risk_score_model import RiskScore
from user.tests.helpers import create_user

Status = PoolQuestion.Status
OFFER = {
    "title": "A twelve week sauna trial in 40 adults",
    "plan": "Randomize 40 adults to sauna or none, and compare blood tests after.",
    "price_usd": 500,
    "months": 6,
}


class ProposalTestCase(TopicPoolTestCase):
    def setUp(self):
        super().setUp()
        patcher = patch("topic_pool.tasks.send_question_update")
        self.updates = patcher.start().delay
        self.addCleanup(patcher.stop)
        self.scientist = create_user(email="lab@example.com", first_name="Grace")
        self.trust(self.scientist)
        self.question = self.make_question(status=Status.IN_ROUND)

    def trust(self, user):
        RiskScore.objects.update_or_create(
            user=user, defaults={"score": TRUSTED_THRESHOLD}
        )

    def post(self, user, action, **body):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client_for(user).post(
                f"/api/pool_question/sauna/{action}/", body, format="json"
            )

    def propose(self, user=None, **changes) -> QuestionProposal:
        response = self.post(user or self.scientist, "proposal", **{**OFFER, **changes})
        self.assertEqual(response.status_code, 200, response.content)
        return QuestionProposal.objects.latest("id")

    def seen_by(self, user=None) -> list[dict]:
        response = self.client_for(user).get("/api/pool_question/sauna/")
        return response.json()["proposals"]


class ProposeTests(ProposalTestCase):
    def test_creates_a_proposal_with_its_own_fundraise(self):
        # Act
        proposal = self.propose()

        # Assert
        post = proposal.application.preregistration_post
        fundraise = Fundraise.objects.get(unified_document=post.unified_document)
        self.assertEqual(post.document_type, "PREREGISTRATION")
        self.assertEqual(fundraise.goal_amount, 500)
        self.assertIsNone(fundraise.end_date)
        self.assertEqual(proposal.application.grant, self.question.grant)
        shown = self.seen_by()[0]
        self.assertEqual(
            (shown["price_usd"], shown["months"], shown["raised_usd"]), (500, 6, 0)
        )
        self.assertEqual(shown["author"]["first_name"], "Grace")

    def test_new_authors_wait_for_a_moderator(self):
        # Arrange
        newcomer = create_user(email="new@example.com")

        # Act
        self.propose(newcomer)

        # Assert
        self.assertEqual(self.seen_by(), [])
        self.assertTrue(self.seen_by(newcomer)[0]["awaiting_approval"])
        self.assertEqual(len(self.seen_by(self.moderator)), 1)

    def test_is_not_shown_as_an_application_to_an_rfp(self):
        # Arrange
        post = self.propose().application.preregistration_post

        # Act
        data = ResearchhubPostSerializer(ResearchhubPost.objects.get(id=post.id)).data

        # Assert
        self.assertEqual(data["grants"], [])

    def test_refuses_questions_that_take_none(self):
        # Arrange
        self.question.status = Status.NEEDS_REWORDING
        self.question.save()

        # Act
        response = self.post(self.scientist, "proposal", **OFFER)

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertFalse(GrantApplication.objects.exists())

    def test_rejects_bad_offers(self):
        # Act / Assert
        for changes in ({"price_usd": 0}, {"months": 0}, {"plan": "Trust me."}):
            with self.subTest(changes):
                response = self.post(self.scientist, "proposal", **{**OFFER, **changes})
                self.assertEqual(response.status_code, 400)

    def test_direct_gifts_do_not_pay_it_out_before_it_is_picked(self):
        # Arrange: fully funded by gifts, and old enough for the daily job
        proposal = self.propose()
        fundraise = Fundraise.objects.get()
        self.add_balance(self.asker, 5000, credits=False)
        FundraiseService().create_contribution(
            self.asker, fundraise, Decimal(1200), use_credits=False
        )
        Fundraise.objects.update(start_date=timezone.now() - timezone.timedelta(days=9))

        # Act
        result = complete_eligible_fundraises()

        # Assert
        fundraise.refresh_from_db()
        self.assertEqual(result["completed_count"], 0)
        self.assertEqual(fundraise.status, Fundraise.OPEN)
        self.assertEqual(self.seen_by()[0]["raised_usd"], 600)
        self.assertIsNone(proposal.picked_on)


class AwardTests(ProposalTestCase):
    def setUp(self):
        super().setUp()
        self.proposal = self.propose()
        self.question.status = Status.PAID
        self.question.save()
        # $1000 for studies
        self.give(self.question.pot, self.asker, 1000)

    def award(self, proposal=None, user=None):
        return self.post(
            user or self.moderator,
            "award",
            proposal_id=(proposal or self.proposal).id,
        )

    def test_pays_the_first_part_and_keeps_the_rest(self):
        # Act
        response = self.award()

        # Assert: 40% of $500 is $200, or 400 RSC
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.scientist.get_available_balance(), 400)
        self.question.pot.refresh_from_db()
        self.assertEqual(self.question.pot.amount_holding, 1600)
        fundraise = Fundraise.objects.get()
        self.assertEqual(fundraise.status, Fundraise.COMPLETED)
        self.assertEqual(fundraise.purchases.get().user, self.bank)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.picked_by, self.moderator)

    def test_becomes_a_study_with_its_payments(self):
        # Act
        data = self.award().json()

        # Assert
        self.assertEqual(data["status"], Status.STUDYING)
        self.assertEqual(data["proposals"], [])
        payments = data["studies"][0]["payments"]
        self.assertEqual([p["usd"] for p in payments], [200, 150, 150])
        self.assertIsNotNone(payments[0]["paid_on"])
        self.assertIsNone(payments[1]["paid_on"])
        self.assertEqual(self.updates.call_args.args[1], Update.STUDY_PICKED)
        self.assertEqual(self.updates.call_args.args[2]["price"], "500")

    def test_money_owed_to_a_picked_study_is_not_spent_again(self):
        # Arrange: $1000, of which $600 is spoken for once the first is picked
        second = self.propose(price_usd=501)
        third = self.propose(price_usd=500)
        self.award()

        # Act / Assert
        too_much = self.award(second)
        self.assertEqual(too_much.status_code, 400)
        self.assertIn("$500.00 left", str(too_much.json()))
        self.assertEqual(self.award(third).status_code, 200)

    def test_a_study_is_paid_once(self):
        # Arrange
        self.award()

        # Act / Assert
        self.assertEqual(self.award().status_code, 400)
        self.assertEqual(self.scientist.get_available_balance(), 400)

    def test_studies_are_picked_after_the_round_closes(self):
        # Arrange
        self.question.status = Status.IN_ROUND
        self.question.save()

        # Act / Assert
        self.assertEqual(self.award().status_code, 400)

    def test_unapproved_proposals_cannot_be_picked(self):
        # Arrange
        ResearchhubUnifiedDocument.objects.filter(
            posts__grant_applications=self.proposal.application
        ).update(status="PENDING")

        # Act
        response = self.award()

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.scientist.get_available_balance(), 0)

    def test_staff_cannot_pick_their_own_study(self):
        # Arrange
        mine = self.propose(self.moderator)

        # Act / Assert
        self.assertEqual(self.award(mine).status_code, 400)

    def test_only_moderators_pick(self):
        # Act / Assert
        self.assertEqual(self.award(user=self.scientist).status_code, 403)
