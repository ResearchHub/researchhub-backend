from datetime import timedelta
from io import StringIO

from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from discussion.models import Vote
from paper.tests.helpers import create_paper
from researchhub_comment.models import RhCommentModel
from researchhub_comment.tests.helpers import create_rh_comment
from user.tests.helpers import create_random_default_user


class ClearVoteBumpedCommentDatesTests(TestCase):
    def setUp(self):
        self.author = create_random_default_user("cleanup_author")
        self.voter = create_random_default_user("cleanup_voter")
        self.paper = create_paper(uploaded_by=self.author)
        self.created = timezone.now() - timedelta(days=3)
        self.bumped = self.created + timedelta(days=1)

    def _comment(self, updated):
        comment = create_rh_comment(paper=self.paper, created_by=self.author)
        RhCommentModel.objects.filter(id=comment.id).update(
            created_date=self.created, updated_date=updated
        )
        return comment

    def _vote(self, comment, at):
        vote = Vote.objects.create(
            created_by=self.voter,
            content_type=ContentType.objects.get_for_model(RhCommentModel),
            object_id=comment.id,
            vote_type=Vote.UPVOTE,
        )
        Vote.objects.filter(id=vote.id).update(created_date=at, updated_date=at)

    def _run(self, *args):
        out = StringIO()
        call_command("clear_vote_bumped_comment_dates", *args, stdout=out)
        return out.getvalue()

    def test_resets_comment_bumped_by_a_vote(self):
        # Arrange
        comment = self._comment(updated=self.bumped)
        self._vote(comment, at=self.bumped + timedelta(milliseconds=40))

        # Act
        out = self._run("--batch-size", "1")

        # Assert
        comment.refresh_from_db()
        self.assertEqual(comment.updated_date, self.created)
        self.assertFalse(comment.is_edited)
        self.assertIn("Reset updated_date on 1 comments", out)

    def test_dry_run_changes_nothing(self):
        # Arrange
        comment = self._comment(updated=self.bumped)
        self._vote(comment, at=self.bumped)

        # Act
        out = self._run("--dry-run")

        # Assert
        comment.refresh_from_db()
        self.assertEqual(comment.updated_date, self.bumped)
        self.assertIn("Would reset updated_date on 1 comments", out)

    def test_keeps_comment_edited_after_its_votes(self):
        # Arrange
        comment = self._comment(updated=self.bumped)
        self._vote(comment, at=self.bumped - timedelta(hours=2))

        # Act
        self._run()

        # Assert
        comment.refresh_from_db()
        self.assertEqual(comment.updated_date, self.bumped)

    def test_keeps_comment_with_no_votes(self):
        # Arrange
        comment = self._comment(updated=self.bumped)

        # Act
        self._run()

        # Assert
        comment.refresh_from_db()
        self.assertEqual(comment.updated_date, self.bumped)
