from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.test import override_settings
from rest_framework import status

from ai_peer_review import tasks
from ai_peer_review.tests.test_review_answers_and_award import AnswersTestBase
from notification.models import Notification
from researchhub_comment.models import RhCommentModel
from review.models.review_model import Review

ON = override_settings(AI_REVIEW_EDITOR_FLOW="on")


class ReviewNoticesTests(AnswersTestBase):
    def _review_row(self, comment_id):
        return Review.objects.create(
            score=4,
            created_by=self.reviewer,
            content_type=ContentType.objects.get_for_model(RhCommentModel),
            object_id=comment_id,
            unified_document=self.post.unified_document,
        )

    def _author_notices(self):
        return Notification.objects.filter(
            notification_type=Notification.COMMENT,
            recipient=self.author,
            action_user=self.reviewer,
        )

    def _rfp_owner_notices(self):
        return Notification.objects.filter(
            notification_type=Notification.PROPOSAL_PEER_REVIEW,
            recipient=self.foundation,
        )

    def test_with_the_setting_off_the_notices_go_when_the_review_is_posted(self):
        # Act
        comment_id = self._post_review(
            self.reviewer,
            {"type": "doc", "content": [{"type": "paragraph"}]},
        ).data["id"]
        self._review_row(comment_id)

        # Assert
        self.assertEqual(self._author_notices().count(), 1)
        self.assertEqual(self._rfp_owner_notices().count(), 1)

    @ON
    @patch.object(tasks.summarize_awarded_answers, "delay")
    def test_with_the_setting_on_the_notices_wait_for_the_award(self, _summaries):
        # Arrange
        bounty = self._open_bounty()
        comment_id = self._post_review(self.reviewer, self._full_review()).data["id"]
        self._review_row(comment_id)
        before = (self._author_notices().count(), self._rfp_owner_notices().count())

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
        self.assertEqual(before, (0, 0))
        self.assertEqual(self._author_notices().count(), 1)
        self.assertEqual(self._rfp_owner_notices().count(), 1)

    @ON
    def test_a_review_created_already_assessed_is_announced_at_once(self):
        # Arrange
        comment_id = self._post_review(
            self.reviewer,
            {"type": "doc", "content": [{"type": "paragraph"}]},
        ).data["id"]
        self.assertEqual(self._author_notices().count(), 0)

        # Act
        Review.objects.create(
            score=4,
            is_assessed=True,
            created_by=self.reviewer,
            content_type=ContentType.objects.get_for_model(RhCommentModel),
            object_id=comment_id,
            unified_document=self.post.unified_document,
        )

        # Assert
        self.assertEqual(self._author_notices().count(), 1)
        self.assertEqual(self._rfp_owner_notices().count(), 1)

    @patch.object(tasks.summarize_awarded_answers, "delay")
    def test_held_notices_go_when_the_setting_is_off_at_award(self, _summaries):
        # Arrange
        with ON:
            bounty = self._open_bounty()
            comment_id = self._post_review(self.reviewer, self._full_review()).data[
                "id"
            ]
            self._review_row(comment_id)

        # Act
        response = self._award(bounty, comment_id, None)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._author_notices().count(), 1)
        self.assertEqual(self._rfp_owner_notices().count(), 1)

    @patch.object(tasks.summarize_awarded_answers, "delay")
    def test_an_award_with_the_setting_off_sends_no_second_notice(self, _summaries):
        # Arrange
        with ON:
            bounty = self._open_bounty()
        comment_id = self._post_review(
            self.reviewer,
            {"type": "doc", "content": [{"type": "paragraph"}]},
        ).data["id"]
        self._review_row(comment_id)

        # Act
        response = self._award(bounty, comment_id, None)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._author_notices().count(), 1)
        self.assertEqual(self._rfp_owner_notices().count(), 1)
