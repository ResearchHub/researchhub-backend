from unittest.mock import MagicMock, patch

from django.contrib.contenttypes.models import ContentType
from django.test import override_settings

from ai_peer_review import tasks
from ai_peer_review.services.editor_review_notice_service import (
    EditorReviewNoticeService,
)
from ai_peer_review.tests.test_review_answers_and_award import AnswersTestBase
from notification.models import Notification
from researchhub_access_group.constants import SENIOR_EDITOR
from researchhub_access_group.models import Permission
from researchhub_comment.models import RhCommentModel
from review.models import Review
from user.related_models.user_model import AI_EXPERT_EMAIL
from user.tests.helpers import create_hub_editor, create_user

ON = override_settings(AI_REVIEW_EDITOR_FLOW="on")


class EditorReviewNoticeTests(AnswersTestBase):
    def setUp(self):
        super().setUp()
        self.editor, _ = create_hub_editor("ern_one", "Hub one")
        self.other_editor, self.hub = create_hub_editor("ern_two", "Hub two")

    def _make_editor(self, user):
        Permission.objects.create(
            access_type=SENIOR_EDITOR,
            content_type=ContentType.objects.get_for_model(self.hub),
            object_id=self.hub.id,
            user=user,
        )

    def _review(self, user=None, **fields):
        return Review.objects.create(
            created_by=user or self.reviewer,
            content_type=ContentType.objects.get_for_model(RhCommentModel),
            object_id=1,
            unified_document=self.post.unified_document,
            **fields,
        )

    def _recipients(self):
        return sorted(
            Notification.objects.filter(
                notification_type=Notification.PROPOSAL_REVIEW_POSTED
            ).values_list("recipient_id", flat=True)
        )

    @ON
    def test_every_editor_gets_one_notice_that_opens_the_reviews_tab(self):
        # Arrange
        self._make_editor(self.editor)
        review = self._review()

        # Act
        EditorReviewNoticeService().send(review.id)
        EditorReviewNoticeService().send(review.id)

        # Assert
        self.assertEqual(
            self._recipients(), sorted([self.editor.id, self.other_editor.id])
        )
        notice = Notification.objects.get(
            notification_type=Notification.PROPOSAL_REVIEW_POSTED,
            recipient=self.editor,
        )
        self.assertTrue(notice.navigation_url.endswith("/reviews"))

    @ON
    def test_the_reviewer_and_the_proposal_author_are_skipped(self):
        # Arrange
        self._make_editor(self.reviewer)
        self._make_editor(self.author)
        review = self._review()

        # Act
        EditorReviewNoticeService().send(review.id)

        # Assert
        self.assertEqual(
            self._recipients(), sorted([self.editor.id, self.other_editor.id])
        )

    @ON
    def test_a_failed_notice_does_not_stop_the_others(self):
        # Arrange
        notifications = MagicMock()
        notifications.send_once.side_effect = [RuntimeError("down"), MagicMock()]

        # Act
        sent = EditorReviewNoticeService(notifications).send(self._review().id)

        # Assert
        self.assertEqual(sent, 1)

    @ON
    def test_the_ai_review_sends_nothing(self):
        # Arrange
        review = self._review(user=create_user(email=AI_EXPERT_EMAIL))

        # Act
        EditorReviewNoticeService().send(review.id)

        # Assert
        self.assertEqual(self._recipients(), [])

    @ON
    @patch.object(tasks.notify_editors_of_review, "delay")
    def test_posting_a_review_queues_the_notices(self, delay):
        # Act
        with self.captureOnCommitCallbacks(execute=True):
            review = self._review()
            self._review(is_assessed=True)

        # Assert
        delay.assert_called_once_with(review.id)

    @patch.object(tasks.notify_editors_of_review, "delay")
    def test_with_the_flow_off_nothing_is_queued_or_sent(self, delay):
        # Act
        with self.captureOnCommitCallbacks(execute=True):
            review = self._review()
        EditorReviewNoticeService().send(review.id)

        # Assert
        delay.assert_not_called()
        self.assertEqual(self._recipients(), [])
