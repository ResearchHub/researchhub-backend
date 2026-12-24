import time
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from ai_peer_review.models import (
    KeyInsightInactiveReason,
    KeyInsightItemState,
    KeyInsightItemType,
    ProposalKeyInsight,
    ProposalKeyInsightItem,
    ProposalReview,
    Status,
)
from ai_peer_review.services.auto_review_bounty import open_auto_review_bounty
from ai_peer_review.services.proposal_key_insights_service import (
    ProposalKeyInsightsService,
)
from purchase.models import Balance
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from reputation.distributions import Distribution as Dist
from reputation.distributor import Distributor
from reputation.models import Bounty, BountyFee
from researchhub_comment.models import RhCommentModel, RhCommentThreadModel
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import PREREGISTRATION
from user.related_models.user_model import FOUNDATION_EMAIL
from user.tests.helpers import create_random_authenticated_user, create_user

ON = override_settings(AI_REVIEW_EDITOR_FLOW="on")


@patch.object(RscExchangeRate, "usd_to_rsc", return_value=300.4)
class AutoReviewBountyTests(APITestCase):
    def setUp(self):
        create_user(email="bank@researchhub.com")
        self.foundation = create_user(email=FOUNDATION_EMAIL)
        BountyFee.objects.create(rh_pct=0.07, dao_pct=0.02)
        Distributor(
            Dist("REWARD", 1_000_000, give_rep=False),
            self.foundation,
            self.foundation,
            time.time(),
            self.foundation,
        ).distribute()
        author = create_random_authenticated_user("arb_author")
        self.post = create_post(
            created_by=author, document_type=PREREGISTRATION, title="Proposal"
        )
        self.review = ProposalReview.objects.create(
            unified_document=self.post.unified_document, status=Status.COMPLETED
        )
        self.key_insight = ProposalKeyInsight.objects.create(
            proposal_review=self.review, status=Status.COMPLETED
        )
        self.first = self._item("Small sample", order=0)
        self.second = self._item(
            "No control", order=1, state=KeyInsightItemState.NEEDS_REVIEW
        )

    def _item(self, label, item_type=KeyInsightItemType.WEAKNESS, **fields):
        return ProposalKeyInsightItem.objects.create(
            key_insight=self.key_insight, item_type=item_type, label=label, **fields
        )

    @ON
    def test_opens_a_150_usd_review_bounty_with_every_weakness(self, _rate):
        # Arrange
        strength = self._item("Clear aims", item_type=KeyInsightItemType.STRENGTH)
        removed = self._item("Off topic", state=KeyInsightItemState.REMOVED)
        resolved = self._item(
            "Fixed", inactive_reason=KeyInsightInactiveReason.RESOLVED
        )

        # Act
        bounty = open_auto_review_bounty(self.review.id)

        # Assert
        self.assertEqual(bounty.created_by, self.foundation)
        self.assertEqual(bounty.bounty_type, Bounty.Type.REVIEW)
        self.assertEqual(bounty.status, Bounty.OPEN)
        self.assertEqual(bounty.amount, Decimal(300))
        self.assertEqual(bounty.unified_document, self.post.unified_document)
        self.assertAlmostEqual(
            bounty.expiration_date,
            timezone.now() + timedelta(days=30),
            delta=timedelta(minutes=1),
        )
        for item in (self.first, self.second):
            item.refresh_from_db()
            self.assertEqual(item.state, KeyInsightItemState.IN_REVIEW)
            self.assertEqual(item.bounty, bounty)
        for item in (strength, removed, resolved):
            item.refresh_from_db()
            self.assertIsNone(item.bounty)
        text = str(bounty.item.comment_content_json)
        self.assertIn("Small sample", text)
        self.assertIn("No control", text)
        self.assertEqual(bounty.item.thread.object_id, self.post.id)

    @ON
    def test_opens_without_charging_the_foundation(self, _rate):
        # Arrange
        before = self.foundation.get_balance()

        # Act
        bounty = open_auto_review_bounty(self.review.id)

        # Assert
        self.assertEqual(self.foundation.get_balance(), before)
        self.assertEqual(bounty.escrow.amount_holding, Decimal(300))

    def _review_comment(self):
        reviewer = create_random_authenticated_user("arb_reviewer")
        thread = RhCommentThreadModel.objects.create(
            content_object=self.post, created_by=reviewer, updated_by=reviewer
        )
        return RhCommentModel.objects.create(
            thread=thread,
            created_by=reviewer,
            updated_by=reviewer,
            comment_content_json={"ops": [{"insert": "My review"}]},
        )

    def _award(self, bounty, comment, amount, decide=True):
        self.client.force_authenticate(self.foundation)
        outcomes = [
            {"item_id": item.id, "outcome": "confirmed"}
            for item in (self.first, self.second)
        ]
        return self.client.post(
            f"/api/bounty/{bounty.id}/approve_bounty/",
            {
                "solutions": [
                    {
                        "content_type": "rhcommentmodel",
                        "object_id": comment.id,
                        "amount": amount,
                    }
                ],
                "key_insight_outcomes": outcomes if decide else [],
            },
            format="json",
        )

    @ON
    def test_the_first_award_pays_the_amount_and_fees_once(self, _rate):
        # Arrange
        bounty = open_auto_review_bounty(self.review.id)
        before = self.foundation.get_balance()

        # Act
        first = self._award(bounty, self._review_comment(), 100)
        second = self._award(bounty, self._review_comment(), 50, decide=False)

        # Assert
        self.assertEqual(first.status_code, status.HTTP_200_OK, first.data)
        self.assertEqual(second.status_code, status.HTTP_200_OK, second.data)
        # 300 RSC plus 9% fees, charged once.
        self.assertEqual(before - self.foundation.get_balance(), Decimal(327))

    @ON
    def test_award_is_refused_when_the_foundation_cannot_pay(self, _rate):
        # Arrange
        bounty = open_auto_review_bounty(self.review.id)
        Balance.objects.create(
            user=self.foundation,
            content_type=ContentType.objects.get_for_model(BountyFee),
            object_id=1,
            amount=f"-{self.foundation.get_balance() - 100}",
        )
        before = self.foundation.get_balance()
        comment = self._review_comment()

        # Act
        response = self._award(bounty, comment, 100)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_402_PAYMENT_REQUIRED)
        self.assertEqual(self.foundation.get_balance(), before)
        bounty.escrow.refresh_from_db()
        self.assertEqual(bounty.escrow.amount_holding, Decimal(300))
        self.assertEqual(bounty.escrow.amount_paid, 0)

    @ON
    def test_an_unpaid_bounty_refunds_nothing_when_it_expires(self, _rate):
        # Arrange
        bounty = open_auto_review_bounty(self.review.id)
        before = self.foundation.get_balance()

        # Act
        closed = bounty.close(Bounty.EXPIRED)

        # Assert
        self.assertTrue(closed)
        self.assertEqual(self.foundation.get_balance(), before)
        bounty.refresh_from_db()
        bounty.escrow.refresh_from_db()
        self.assertEqual(bounty.status, Bounty.EXPIRED)
        self.assertEqual(bounty.escrow.amount_holding, 0)
        self.assertEqual(bounty.escrow.status, bounty.escrow.EXPIRED)

    @ON
    def test_an_unpaid_bounty_refunds_only_what_its_creator_added(self, _rate):
        # Arrange
        bounty = open_auto_review_bounty(self.review.id)
        Bounty.objects.create(
            parent=bounty,
            escrow=bounty.escrow,
            amount=50,
            created_by=self.foundation,
            item=bounty.item,
            unified_document=bounty.unified_document,
        )
        bounty.escrow.amount_holding += 50
        bounty.escrow.save()
        before = self.foundation.get_balance()

        # Act
        closed = bounty.close(Bounty.EXPIRED)

        # Assert
        self.assertTrue(closed)
        self.assertEqual(self.foundation.get_balance() - before, 50)
        bounty.escrow.refresh_from_db()
        self.assertEqual(bounty.escrow.amount_holding, 0)
        self.assertEqual(bounty.escrow.status, bounty.escrow.EXPIRED)

    @ON
    def test_a_paid_bounty_refunds_what_is_left_when_it_expires(self, _rate):
        # Arrange
        bounty = open_auto_review_bounty(self.review.id)
        self._award(bounty, self._review_comment(), 100)
        before = self.foundation.get_balance()

        # Act
        bounty.refresh_from_db()
        bounty.close(Bounty.EXPIRED)

        # Assert
        self.assertEqual(self.foundation.get_balance() - before, Decimal(200))

    def test_nothing_while_the_setting_is_off(self, _rate):
        # Act
        bounty = open_auto_review_bounty(self.review.id)

        # Assert
        self.assertIsNone(bounty)
        self.assertFalse(Bounty.objects.exists())

    @ON
    def test_a_proposal_gets_one_review_bounty_only(self, _rate):
        # Arrange
        first = open_auto_review_bounty(self.review.id)
        first.status = Bounty.EXPIRED
        first.save(update_fields=["status"])
        self._item("Found later")

        # Act
        again = open_auto_review_bounty(self.review.id)

        # Assert
        self.assertIsNone(again)
        self.assertEqual(Bounty.objects.count(), 1)

    @ON
    def test_nothing_when_the_proposal_ever_had_any_bounty(self, _rate):
        # Arrange: a cancelled bounty of another type
        first = open_auto_review_bounty(self.review.id)
        first.status = Bounty.CANCELLED
        first.bounty_type = Bounty.Type.ANSWER
        first.save(update_fields=["status", "bounty_type"])
        ProposalKeyInsightItem.objects.update(bounty=None)
        self._item("Found later")

        # Act
        again = open_auto_review_bounty(self.review.id)

        # Assert
        self.assertIsNone(again)
        self.assertEqual(Bounty.objects.count(), 1)

    @ON
    def test_nothing_without_an_active_weakness(self, _rate):
        # Arrange
        ProposalKeyInsightItem.objects.update(state=KeyInsightItemState.REMOVED)

        # Act
        bounty = open_auto_review_bounty(self.review.id)

        # Assert
        self.assertIsNone(bounty)
        self.assertFalse(Bounty.objects.exists())


@patch(
    "ai_peer_review.services.proposal_key_insights_service.get_proposal_markdown",
    return_value="# Proposal",
)
@patch("ai_peer_review.services.proposal_key_insights_service.BedrockLLMService")
@patch("ai_peer_review.tasks.auto_open_review_bounty.delay")
class KeyInsightsRunQueuesTheBountyTests(TestCase):
    def setUp(self):
        author = create_random_authenticated_user("arb_run")
        post = create_post(
            created_by=author, document_type=PREREGISTRATION, title="Proposal"
        )
        self.review = ProposalReview.objects.create(
            unified_document=post.unified_document, status=Status.COMPLETED
        )

    def _run(self, mock_bedrock):
        mock_bedrock.return_value.model_id = "us.test.model"
        mock_bedrock.return_value.invoke.return_value = (
            '{"summary_first": "A.", "summary_second": "B.", "facts": [],'
            ' "current": [], "new_strengths": [],'
            ' "new_weaknesses": [{"label": "Weak", "description": "D."}]}'
        )
        with self.captureOnCommitCallbacks(execute=True):
            ProposalKeyInsightsService().run(self.review.id, force=True)

    @ON
    def test_a_finished_run_queues_the_bounty(self, mock_delay, mock_bedrock, _md):
        # Act
        self._run(mock_bedrock)

        # Assert
        mock_delay.assert_called_once_with(self.review.id)

    def test_nothing_is_queued_while_the_setting_is_off(
        self, mock_delay, mock_bedrock, _md
    ):
        # Act
        self._run(mock_bedrock)

        # Assert
        mock_delay.assert_not_called()
