from datetime import timedelta

from rest_framework.test import APITestCase

from discussion.views import save_vote_score
from paper.tests.helpers import create_paper
from researchhub_comment.models import RhCommentModel
from researchhub_comment.tests.helpers import create_rh_comment
from user.tests.helpers import create_random_default_user


class CommentVoteTests(APITestCase):
    def setUp(self):
        self.author = create_random_default_user("vote_author")
        self.voter = create_random_default_user("vote_voter")
        self.paper = create_paper(uploaded_by=self.author)
        self.comment = create_rh_comment(paper=self.paper, created_by=self.author)
        # Push the comment's dates into the past, so a bump would show.
        self.old_date = self.comment.created_date - timedelta(days=2)
        RhCommentModel.objects.filter(id=self.comment.id).update(
            created_date=self.old_date, updated_date=self.old_date
        )

    def _vote(self, action):
        self.client.force_authenticate(self.voter)
        return self.client.post(
            f"/api/paper/{self.paper.id}/comments/{self.comment.id}/{action}/"
        )

    def test_upvote_changes_score_but_not_updated_date(self):
        # Act
        res = self._vote("upvote")

        # Assert
        self.assertEqual(res.status_code, 201)
        self.comment.refresh_from_db()
        self.assertEqual(self.comment.score, 1)
        self.assertEqual(self.comment.updated_date, self.old_date)
        self.assertFalse(self.comment.is_edited)

    def test_changing_a_vote_does_not_mark_comment_edited(self):
        # Arrange
        self._vote("upvote")

        # Act
        res = self._vote("downvote")

        # Assert
        self.assertEqual(res.status_code, 200)
        self.comment.refresh_from_db()
        self.assertEqual(self.comment.score, -1)
        self.assertEqual(self.comment.updated_date, self.old_date)

    def test_vote_does_not_overwrite_an_edit_saved_meanwhile(self):
        # Arrange: the vote works on a copy loaded before someone else's edit.
        stale_copy = RhCommentModel.objects.get(id=self.comment.id)
        RhCommentModel.objects.filter(id=self.comment.id).update(
            comment_content_json={"text": "edited"}
        )

        # Act
        stale_copy.score += 1
        save_vote_score(stale_copy)

        # Assert
        self.comment.refresh_from_db()
        self.assertEqual(self.comment.comment_content_json, {"text": "edited"})
        self.assertEqual(self.comment.score, 1)
