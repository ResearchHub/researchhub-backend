from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from ai_peer_review.models import (
    ProposalKeyInsight,
    ProposalReview,
    RecheckStatus,
    Status,
)
from ai_peer_review.services.auto_run_guards import (
    REVIEW,
    SKIP_DAILY_LIMIT,
    SKIP_UNCHANGED,
    AutoRunGuardsService,
)
from ai_peer_review.services.proposal_review_service import proposal_input_hash
from purchase.models import Grant
from researchhub_comment.constants.rh_comment_thread_types import COMMUNITY_REVIEW
from researchhub_comment.models import RhCommentModel, RhCommentThreadModel
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import PREREGISTRATION
from review.models import Review
from user.tests.helpers import create_random_authenticated_user

PROPOSAL_TEXT = "We will test 120 cattle in six herds."
GUARDS = "ai_peer_review.services.auto_run_guards"


class GuardTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.user = create_random_authenticated_user("guard_user")
        self.post = create_post(
            created_by=self.user,
            document_type=PREREGISTRATION,
            title="Guard test",
        )
        self.ud = self.post.unified_document
        self.grant = Grant.objects.create(
            created_by=self.user,
            unified_document=self.ud,
            amount=Decimal(10000),
            description="Desc",
            status=Grant.OPEN,
        )

    def tearDown(self):
        cache.clear()

    def _review(self, ud=None, **fields):
        fields.setdefault("status", Status.PENDING)
        return ProposalReview.objects.create(
            unified_document=ud or self.ud,
            grant=self.grant,
            created_by=self.user,
            **fields,
        )


class ProposalReviewGuardsTests(GuardTestCase):
    def test_skip_when_no_grant(self):
        # Arrange
        pr = ProposalReview.objects.create(
            unified_document=self.ud, grant=None, created_by=self.user
        )

        # Act
        skip, reason = AutoRunGuardsService.should_skip_proposal_review(pr)

        # Assert
        self.assertTrue(skip)
        self.assertEqual(reason, "no_grant")

    def test_skip_when_processing(self):
        # Arrange
        pr = self._review(status=Status.PROCESSING)

        # Act
        skip, reason = AutoRunGuardsService.should_skip_proposal_review(pr)

        # Assert
        self.assertTrue(skip)
        self.assertEqual(reason, "processing")

    def test_stale_processing_run_does_not_block(self):
        # Arrange: a worker was stopped mid-run an hour ago
        pr = self._review(status=Status.PROCESSING)
        ProposalReview.objects.filter(pk=pr.pk).update(
            updated_date=timezone.now() - timedelta(hours=1)
        )
        pr.refresh_from_db()

        # Act
        skip, _reason = AutoRunGuardsService.should_skip_proposal_review(pr)

        # Assert
        self.assertFalse(skip)

    @patch(f"{GUARDS}.get_proposal_markdown", return_value=PROPOSAL_TEXT)
    def test_skip_when_text_is_unchanged(self, _md):
        # Arrange
        pr = self._review(
            status=Status.COMPLETED,
            last_input_hash=proposal_input_hash(PROPOSAL_TEXT),
        )

        # Act
        skip, reason = AutoRunGuardsService.should_skip_proposal_review(pr)

        # Assert
        self.assertTrue(skip)
        self.assertEqual(reason, SKIP_UNCHANGED)

    @patch(f"{GUARDS}.get_proposal_markdown", return_value=PROPOSAL_TEXT + " Now 200.")
    def test_runs_when_text_changed(self, _md):
        # Arrange
        pr = self._review(
            status=Status.COMPLETED,
            last_input_hash=proposal_input_hash(PROPOSAL_TEXT),
        )

        # Act
        skip, _reason = AutoRunGuardsService.should_skip_proposal_review(pr)

        # Assert
        self.assertFalse(skip)

    @patch(f"{GUARDS}.get_proposal_markdown", return_value=PROPOSAL_TEXT)
    def test_force_runs_unchanged_text(self, _md):
        # Arrange
        pr = self._review(
            status=Status.COMPLETED,
            last_input_hash=proposal_input_hash(PROPOSAL_TEXT),
        )

        # Act
        skip, _reason = AutoRunGuardsService.should_skip_proposal_review(pr, force=True)

        # Assert
        self.assertFalse(skip)

    @override_settings(AI_REVIEW_DAILY_CAP_PER_PROPOSAL=1)
    def test_daily_cap_per_proposal_applies_to_forced_runs(self):
        # Arrange
        pr = self._review()
        AutoRunGuardsService.should_skip_proposal_review(pr)

        # Act
        skip, reason = AutoRunGuardsService.should_skip_proposal_review(pr, force=True)

        # Assert
        self.assertTrue(skip)
        self.assertEqual(reason, SKIP_DAILY_LIMIT)

    @override_settings(AI_REVIEW_DAILY_CAP_PER_PROPOSAL=1)
    def test_cap_is_per_proposal(self):
        # Arrange
        other = create_post(
            created_by=self.user, document_type=PREREGISTRATION, title="Other"
        )
        AutoRunGuardsService.should_skip_proposal_review(self._review())

        # Act
        skip, _reason = AutoRunGuardsService.should_skip_proposal_review(
            self._review(ud=other.unified_document)
        )

        # Assert
        self.assertFalse(skip)


class TokenAndLockTests(GuardTestCase):
    def test_newer_token_replaces_older(self):
        # Arrange
        first = AutoRunGuardsService.new_token(REVIEW, self.post.id)

        # Act
        second = AutoRunGuardsService.new_token(REVIEW, self.post.id)

        # Assert
        self.assertFalse(
            AutoRunGuardsService.is_latest_token(REVIEW, self.post.id, first)
        )
        self.assertTrue(
            AutoRunGuardsService.is_latest_token(REVIEW, self.post.id, second)
        )

    def test_second_run_waits_and_asks_for_one_follow_up(self):
        # Arrange
        self.assertTrue(AutoRunGuardsService.acquire_run_lock(REVIEW, 7))

        # Act
        second = AutoRunGuardsService.acquire_run_lock(REVIEW, 7)
        third = AutoRunGuardsService.acquire_run_lock(REVIEW, 7)

        # Assert
        self.assertFalse(second)
        self.assertFalse(third)
        self.assertTrue(AutoRunGuardsService.release_run_lock(REVIEW, 7))
        self.assertTrue(AutoRunGuardsService.acquire_run_lock(REVIEW, 7))
        self.assertFalse(AutoRunGuardsService.release_run_lock(REVIEW, 7))


class InputHashTests(TestCase):
    def test_spacing_changes_do_not_change_the_hash(self):
        # Act
        a = proposal_input_hash("We will test\n\n120 cattle.  ")
        b = proposal_input_hash("We will test 120 cattle.")

        # Assert
        self.assertEqual(a, b)

    def test_a_changed_word_changes_the_hash(self):
        # Act
        a = proposal_input_hash("We will test 120 cattle.")
        b = proposal_input_hash("We will test 12 cattle.")

        # Assert
        self.assertNotEqual(a, b)


class RecheckStatusTests(GuardTestCase):
    def test_pending_keeps_the_last_recheck_time(self):
        # Arrange
        pr = self._review(status=Status.COMPLETED)
        ki = ProposalKeyInsight.objects.create(proposal_review=pr)
        AutoRunGuardsService.set_recheck_status([pr.id], RecheckStatus.DONE)
        ki.refresh_from_db()
        done_at = ki.rechecked_at

        # Act
        AutoRunGuardsService.set_recheck_status([pr.id], RecheckStatus.PENDING)

        # Assert
        ki.refresh_from_db()
        self.assertIsNotNone(done_at)
        self.assertEqual(ki.recheck_status, RecheckStatus.PENDING)
        self.assertEqual(ki.rechecked_at, done_at)


class KeyInsightsGuardsTests(GuardTestCase):
    def test_skip_when_proposal_review_not_completed(self):
        # Act
        skip, reason = AutoRunGuardsService.should_skip_key_insights(self._review())

        # Assert
        self.assertTrue(skip)
        self.assertEqual(reason, "proposal_review_not_completed")

    def test_skip_completed_without_assessed_comments(self):
        # Arrange
        pr = self._review(status=Status.COMPLETED)

        # Act
        skip, reason = AutoRunGuardsService.should_skip_key_insights(pr)

        # Assert
        self.assertTrue(skip)
        self.assertEqual(reason, "no_assessed_comments")

    def test_passes_when_assessed_comment_exists(self):
        # Arrange
        thread = RhCommentThreadModel.objects.create(
            content_object=self.post,
            created_by=self.user,
            updated_by=self.user,
        )
        comment = RhCommentModel.objects.create(
            comment_content_json={"ops": [{"insert": "hello"}]},
            thread=thread,
            created_by=self.user,
            updated_by=self.user,
            comment_type=COMMUNITY_REVIEW,
        )
        Review.objects.create(
            content_type=ContentType.objects.get_for_model(RhCommentModel),
            object_id=comment.id,
            unified_document=self.ud,
            created_by=self.user,
            score=3.0,
            is_assessed=True,
        )
        pr = self._review(status=Status.COMPLETED)

        # Act
        skip, _reason = AutoRunGuardsService.should_skip_key_insights(pr)

        # Assert
        self.assertFalse(skip)

    @override_settings(AI_KEY_INSIGHTS_DAILY_CAP_PER_PROPOSAL=1)
    def test_daily_cap_applies_to_forced_runs(self):
        # Arrange
        pr = self._review(status=Status.COMPLETED)
        AutoRunGuardsService.should_skip_key_insights(pr, force=True)

        # Act
        skip, reason = AutoRunGuardsService.should_skip_key_insights(pr, force=True)

        # Assert
        self.assertTrue(skip)
        self.assertEqual(reason, SKIP_DAILY_LIMIT)
