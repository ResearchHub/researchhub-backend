from decimal import Decimal
from unittest.mock import patch

from django.test import override_settings
from rest_framework import status

from ai_peer_review import tasks
from ai_peer_review.models import ProposalReview, Status
from ai_peer_review.serializers import ProposalReviewSerializer
from ai_peer_review.services.proposal_review_comment_service import (
    get_proposal_review_ai_expert_comment,
    upsert_proposal_review_comment,
)
from ai_peer_review.tests.test_review_answers_and_award import AnswersTestBase
from feed.services.proposal_ranking_service import assessed_review_queryset
from feed.views.funding_cache_mixin import FundingCacheMixin
from notification.models import Notification
from purchase.models import Grant
from review.models import Review
from user.related_models.user_model import AI_EXPERT_EMAIL, User
from user.tests.helpers import create_hub_editor

ON = override_settings(AI_REVIEW_EDITOR_FLOW="on")

RESULT_DATA = {
    "overall_summary": "Strong fit.",
    "categories": {
        "overall_impact": {
            "score": "High",
            "items": {"novelty": {"justification": "Clear novelty."}},
        },
    },
}


@patch.object(FundingCacheMixin, "invalidate_funding_feed_cache")
class AiReviewAssessmentTests(AnswersTestBase):
    def setUp(self):
        super().setUp()
        self.ai_user = User.objects.create(
            email=AI_EXPERT_EMAIL, first_name="AI", last_name="Expert"
        )
        self.editor, _hub = create_hub_editor("ara_editor", "ara_hub")
        self.review.overall_score_numeric = 2
        self.review.result_data = RESULT_DATA
        self.review.save()

    def _ai_review_row(self):
        return Review.objects.get(created_by=self.ai_user)

    def _author_notices(self):
        return Notification.objects.filter(
            notification_type=Notification.COMMENT,
            recipient=self.author,
            action_user=self.ai_user,
        )

    def _payload_is_assessed(self):
        return ProposalReviewSerializer(self.review).data["is_assessed"]

    def _finish(self):
        self.client.force_authenticate(self.editor)
        return self.client.post(
            f"/api/ai_peer_review/proposal-review/{self.review.id}/finish/"
        )

    def test_with_the_setting_off_the_ai_review_counts_at_once(self, _cache):
        # Act
        upsert_proposal_review_comment(self.review)

        # Assert
        self.assertTrue(self._ai_review_row().is_assessed)
        self.assertTrue(self._payload_is_assessed())
        self.assertEqual(self._author_notices().count(), 1)

    @ON
    def test_with_the_setting_on_a_new_ai_review_does_not_count(self, _cache):
        # Act
        upsert_proposal_review_comment(self.review)
        upsert_proposal_review_comment(self.review)

        # Assert
        row = self._ai_review_row()
        self.assertFalse(row.is_assessed)
        self.assertFalse(assessed_review_queryset().filter(id=row.id).exists())
        self.assertFalse(self._payload_is_assessed())
        self.assertEqual(self._author_notices().count(), 0)

    @ON
    def test_all_clear_makes_it_count_and_a_rerun_keeps_it(self, cache):
        # Arrange
        upsert_proposal_review_comment(self.review)

        cache.reset_mock()

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            response = self._finish()
        cache_calls = cache.call_count
        upsert_proposal_review_comment(self.review)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["is_assessed"])
        self.assertTrue(self._ai_review_row().is_assessed)
        self.assertEqual(self._author_notices().count(), 1)
        self.assertEqual(cache_calls, 1)

    @ON
    def test_reopen_keeps_it_counted(self, _cache):
        # Arrange
        upsert_proposal_review_comment(self.review)
        self._finish()

        # Act
        response = self.client.post(
            f"/api/ai_peer_review/proposal-review/{self.review.id}/reopen/"
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(self._ai_review_row().is_assessed)

    @ON
    @patch.object(tasks.summarize_awarded_answers, "delay")
    def test_an_award_that_decides_every_point_makes_it_count(self, _s, _cache):
        # Arrange
        upsert_proposal_review_comment(self.review)
        bounty = self._open_bounty()
        comment_id = self._post_review(self.reviewer, self._full_review()).data["id"]

        # Act
        response = self._award(
            bounty,
            comment_id,
            [
                {"item_id": self.one.id, "outcome": "confirmed"},
                {"item_id": self.two.id, "outcome": "not_confirmed"},
            ],
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(self._ai_review_row().is_assessed)

    @ON
    def test_finish_before_the_ai_comment_exists_does_nothing(self, _cache):
        # Act
        response = self._finish()

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["is_assessed"])
        self.assertFalse(Review.objects.filter(created_by=self.ai_user).exists())

    def test_before_the_ai_review_finishes_it_is_unknown(self, _cache):
        # Arrange
        self.review.status = "processing"
        self.review.save()

        # Act
        value = self._payload_is_assessed()

        # Assert
        self.assertIsNone(value)

    @ON
    def test_each_grant_reads_its_own_ai_review(self, _cache):
        # Arrange
        other_grant = Grant.objects.create(
            created_by=self.foundation,
            unified_document=self.review.grant.unified_document,
            amount=Decimal(5000),
            description="Other RFP",
            status=Grant.OPEN,
        )
        other = ProposalReview.objects.create(
            unified_document=self.post.unified_document,
            grant=other_grant,
            status=Status.COMPLETED,
            overall_score_numeric=2,
            result_data=RESULT_DATA,
        )
        upsert_proposal_review_comment(self.review)
        upsert_proposal_review_comment(other)

        # Act
        Review.objects.filter(
            object_id=get_proposal_review_ai_expert_comment(other).id
        ).update(is_assessed=True)

        # Assert
        self.assertFalse(self._payload_is_assessed())
        self.assertTrue(ProposalReviewSerializer(other).data["is_assessed"])
