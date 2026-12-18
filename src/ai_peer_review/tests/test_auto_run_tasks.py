from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from ai_peer_review import tasks
from ai_peer_review.models import (
    ProposalKeyInsight,
    ProposalReview,
    RecheckStatus,
    Status,
)
from ai_peer_review.services.auto_run_guards import REVIEW, AutoRunGuardsService
from ai_peer_review.services.proposal_review_service import proposal_input_hash
from purchase.models import Grant
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import PREREGISTRATION
from user.tests.helpers import create_random_authenticated_user

PROPOSAL_TEXT = "We will test 120 cattle in six herds."


class TaskTestBase(TestCase):
    def setUp(self):
        cache.clear()
        self.user = create_random_authenticated_user("task_user")
        self.post = create_post(
            created_by=self.user, document_type=PREREGISTRATION, title="Task test"
        )
        self.ud = self.post.unified_document
        self.grant = Grant.objects.create(
            created_by=self.user,
            unified_document=self.ud,
            amount=Decimal(10000),
            description="Desc",
            status=Grant.OPEN,
        )
        self.review = ProposalReview.objects.create(
            unified_document=self.ud,
            grant=self.grant,
            created_by=self.user,
            status=Status.COMPLETED,
            last_input_hash=proposal_input_hash(PROPOSAL_TEXT),
        )
        self.key_insight = ProposalKeyInsight.objects.create(
            proposal_review=self.review, status=Status.COMPLETED
        )

    def tearDown(self):
        cache.clear()

    def _recheck_status(self):
        self.key_insight.refresh_from_db()
        return self.key_insight.recheck_status


class AutoRunTaskTests(TaskTestBase):
    @override_settings(AI_REVIEW_SAVE_DELAY_SECONDS=900)
    @patch.object(tasks.auto_run_proposal_reviews_for_post, "apply_async")
    def test_save_schedules_a_delayed_run_and_marks_pending(self, mock_async):
        # Act
        tasks.schedule_proposal_reviews_after_save(self.post.id)

        # Assert
        kwargs = mock_async.call_args.kwargs
        self.assertEqual(kwargs["countdown"], 900)
        self.assertEqual(kwargs["args"], [self.post.id])
        self.assertTrue(kwargs["kwargs"]["token"])
        self.assertEqual(self._recheck_status(), RecheckStatus.PENDING)

    @patch.object(tasks.guarded_run_proposal_review, "delay")
    def test_run_from_an_older_save_is_dropped(self, mock_delay):
        # Arrange
        old = AutoRunGuardsService.new_token(REVIEW, self.post.id)
        AutoRunGuardsService.new_token(REVIEW, self.post.id)

        # Act
        tasks.auto_run_proposal_reviews_for_post(self.post.id, token=old)

        # Assert
        mock_delay.assert_not_called()

    @patch(
        "ai_peer_review.services.auto_run_guards.get_proposal_markdown",
        return_value=PROPOSAL_TEXT,
    )
    @patch.object(tasks, "run_proposal_review")
    def test_unchanged_text_does_not_run_and_marks_done(self, mock_run, _md):
        # Act
        tasks.guarded_run_proposal_review(self.review.id)

        # Assert
        mock_run.assert_not_called()
        self.assertEqual(self._recheck_status(), RecheckStatus.DONE)

    @override_settings(AI_REVIEW_DAILY_CAP_PER_PROPOSAL=0)
    @patch.object(tasks, "run_proposal_review")
    def test_daily_limit_does_not_run_and_marks_skipped(self, mock_run):
        # Act
        tasks.guarded_run_proposal_review(self.review.id, force=True)

        # Assert
        mock_run.assert_not_called()
        self.assertEqual(self._recheck_status(), RecheckStatus.SKIPPED_LIMIT)

    @patch.object(tasks, "run_proposal_review")
    def test_failed_run_marks_failed(self, mock_run):
        # Arrange
        def _fail(review_id):
            ProposalReview.objects.filter(pk=review_id).update(status=Status.FAILED)

        mock_run.side_effect = _fail

        # Act
        tasks.guarded_run_proposal_review(self.review.id, force=True)

        # Assert
        self.assertEqual(self._recheck_status(), RecheckStatus.FAILED)

    @patch.object(tasks.guarded_run_proposal_review, "apply_async")
    @patch.object(tasks, "run_proposal_review")
    def test_trigger_during_a_run_gives_one_follow_up(self, mock_run, mock_async):
        # Arrange
        def _second_trigger_while_running(review_id):
            tasks.guarded_run_proposal_review(review_id, force=True)
            tasks.guarded_run_proposal_review(review_id, force=True)

        mock_run.side_effect = _second_trigger_while_running

        # Act
        tasks.guarded_run_proposal_review(self.review.id, force=True)

        # Assert
        self.assertEqual(mock_run.call_count, 1)
        mock_async.assert_called_once_with(
            args=[self.review.id, True], countdown=tasks.FOLLOW_UP_DELAY_SECONDS
        )

    @override_settings(AI_KEY_INSIGHTS_DELAY_SECONDS=120)
    @patch.object(tasks.auto_run_proposal_key_insights_for_ud, "apply_async")
    def test_key_insights_are_scheduled_with_a_short_delay(self, mock_async):
        # Act
        tasks.schedule_key_insights_for_ud(self.ud.id)

        # Assert
        kwargs = mock_async.call_args.kwargs
        self.assertEqual(kwargs["countdown"], 120)
        self.assertTrue(kwargs["kwargs"]["force"])
        self.assertEqual(self._recheck_status(), RecheckStatus.PENDING)

    @override_settings(AI_KEY_INSIGHTS_DAILY_CAP_PER_PROPOSAL=0)
    @patch("ai_peer_review.tasks.ProposalKeyInsightsService.run")
    def test_key_insights_daily_limit_marks_skipped(self, mock_run):
        # Act
        tasks.guarded_run_proposal_key_insights(self.review.id, force=True)

        # Assert
        mock_run.assert_not_called()
        self.assertEqual(self._recheck_status(), RecheckStatus.SKIPPED_LIMIT)


@patch.object(tasks.guarded_run_proposal_review, "delay")
@patch.object(tasks.guarded_run_proposal_key_insights, "delay")
class RetrySkippedRunsTests(TaskTestBase):
    """The daily job that re-runs what a cap skipped or a stopped worker left."""

    def _skip_for_limit(self):
        ProposalKeyInsight.objects.filter(pk=self.key_insight.pk).update(
            recheck_status=RecheckStatus.SKIPPED_LIMIT
        )

    @patch(
        "ai_peer_review.services.auto_run_guards.get_proposal_markdown",
        return_value=PROPOSAL_TEXT,
    )
    def test_skipped_with_unchanged_text_reruns_key_insights(
        self, _md, mock_ki, mock_review
    ):
        # Arrange
        self._skip_for_limit()

        # Act
        tasks.retry_skipped_ai_runs()

        # Assert
        mock_ki.assert_called_once_with(self.review.id, True)
        mock_review.assert_not_called()

    @patch(
        "ai_peer_review.services.auto_run_guards.get_proposal_markdown",
        return_value=PROPOSAL_TEXT + " Edited.",
    )
    def test_skipped_with_changed_text_reruns_the_ai_review(
        self, _md, mock_ki, mock_review
    ):
        # Arrange
        self._skip_for_limit()

        # Act
        tasks.retry_skipped_ai_runs()

        # Assert
        mock_review.assert_called_once_with(self.review.id, False)
        mock_ki.assert_not_called()

    def test_stale_processing_review_is_rerun(self, mock_ki, mock_review):
        # Arrange
        ProposalReview.objects.filter(pk=self.review.pk).update(
            status=Status.PROCESSING,
            updated_date=timezone.now() - timedelta(hours=1),
        )

        # Act
        tasks.retry_skipped_ai_runs()

        # Assert
        mock_review.assert_called_once_with(self.review.id, False)

    @patch(
        "ai_peer_review.services.auto_run_guards.get_proposal_markdown",
        return_value=PROPOSAL_TEXT + " Edited.",
    )
    def test_recheck_pending_for_hours_is_rerun(self, _md, mock_ki, mock_review):
        # Arrange: the save's scheduled task was lost three hours ago
        ProposalKeyInsight.objects.filter(pk=self.key_insight.pk).update(
            recheck_status=RecheckStatus.PENDING,
            updated_date=timezone.now() - timedelta(hours=3),
        )

        # Act
        tasks.retry_skipped_ai_runs()

        # Assert
        mock_review.assert_called_once_with(self.review.id, False)

    def test_recently_pending_recheck_is_left_alone(self, mock_ki, mock_review):
        # Arrange: a save scheduled a run a few minutes ago
        ProposalKeyInsight.objects.filter(pk=self.key_insight.pk).update(
            recheck_status=RecheckStatus.PENDING
        )

        # Act
        tasks.retry_skipped_ai_runs()

        # Assert
        mock_review.assert_not_called()
        mock_ki.assert_not_called()

    @patch(
        "ai_peer_review.services.auto_run_guards.get_proposal_markdown",
        return_value=PROPOSAL_TEXT + " Edited.",
    )
    def test_capped_review_without_key_insights_is_rerun(
        self, _md, mock_ki, mock_review
    ):
        # Arrange: the review cap skipped a changed proposal with no key
        # insights row to hold the mark
        self.key_insight.delete()
        ProposalReview.objects.filter(pk=self.review.pk).update(
            updated_date=timezone.now() - timedelta(hours=1)
        )

        # Act
        tasks.retry_skipped_ai_runs()

        # Assert
        mock_review.assert_called_once_with(self.review.id, False)

    @patch(
        "ai_peer_review.services.auto_run_guards.get_proposal_markdown",
        return_value=PROPOSAL_TEXT,
    )
    def test_review_without_key_insights_gets_them(self, _md, mock_ki, mock_review):
        # Arrange
        self.key_insight.delete()
        ProposalReview.objects.filter(pk=self.review.pk).update(
            updated_date=timezone.now() - timedelta(hours=1)
        )

        # Act
        tasks.retry_skipped_ai_runs()

        # Assert
        mock_ki.assert_called_once_with(self.review.id, True)
        mock_review.assert_not_called()

    def test_old_review_without_a_text_hash_is_left_alone(self, mock_ki, mock_review):
        # Arrange: finished before hashes were saved, never got key insights
        self.key_insight.delete()
        ProposalReview.objects.filter(pk=self.review.pk).update(
            last_input_hash="", updated_date=timezone.now() - timedelta(days=30)
        )

        # Act
        tasks.retry_skipped_ai_runs()

        # Assert
        mock_ki.assert_not_called()
        mock_review.assert_not_called()

    def test_just_finished_review_waiting_for_key_insights_is_left_alone(
        self, mock_ki, mock_review
    ):
        # Arrange: key insights are scheduled 2 minutes after the review
        self.key_insight.delete()

        # Act
        tasks.retry_skipped_ai_runs()

        # Assert
        mock_ki.assert_not_called()
        mock_review.assert_not_called()

    def test_running_and_finished_runs_are_left_alone(self, mock_ki, mock_review):
        # Arrange: a review that is running now, and one that finished
        ProposalReview.objects.filter(pk=self.review.pk).update(
            status=Status.PROCESSING
        )
        ProposalKeyInsight.objects.filter(pk=self.key_insight.pk).update(
            recheck_status=RecheckStatus.DONE
        )

        # Act
        tasks.retry_skipped_ai_runs()

        # Assert
        mock_review.assert_not_called()
        mock_ki.assert_not_called()
