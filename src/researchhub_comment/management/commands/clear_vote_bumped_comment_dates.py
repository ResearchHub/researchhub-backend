"""
Undo comment `updated_date` bumps that came from votes, not edits.

Until votes saved only the score, every vote moved the comment's
`updated_date`, and the web showed "(Edited: ...)" on comments nobody edited.
There is no edit log, so a real edit can't be told apart from a vote after
the fact. This resets `updated_date` to `created_date` where the last bump
lines up with one of the comment's votes. A comment edited for real and voted
on later loses its "Edited" label; comments whose last change isn't a vote are
left alone.

Not reversible (the old values are not kept). Run with --dry-run first:

    python manage.py clear_vote_bumped_comment_dates --dry-run
"""

from datetime import timedelta

from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand
from django.db.models import Exists, F, Max, OuterRef, Q

from discussion.models import Vote
from researchhub_comment.models import RhCommentModel

# The vote's save ran right before the vote row was written, so the two
# timestamps are milliseconds apart; a few seconds leaves room for slow requests.
VOTE_WINDOW = timedelta(seconds=3)
# Matches RhCommentModel.is_edited.
EDITED_AFTER = timedelta(seconds=5)


def vote_bumped_comments(id_from, id_to):
    """Comments in [id_from, id_to) whose last update lines up with a vote."""
    bumped_at = OuterRef("updated_date")
    vote_at_bump = Vote.objects.filter(
        content_type=ContentType.objects.get_for_model(RhCommentModel),
        object_id=OuterRef("pk"),
    ).filter(
        Q(created_date__gte=bumped_at - VOTE_WINDOW)
        & Q(created_date__lte=bumped_at + VOTE_WINDOW)
        | Q(updated_date__gte=bumped_at - VOTE_WINDOW)
        & Q(updated_date__lte=bumped_at + VOTE_WINDOW)
    )
    return RhCommentModel.all_objects.filter(
        id__gte=id_from,
        id__lt=id_to,
        updated_date__gt=F("created_date") + EDITED_AFTER,
    ).filter(Exists(vote_at_bump))


class Command(BaseCommand):
    help = "Reset updated_date on comments whose last update was a vote."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Count the comments that would change, without changing them.",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=5000,
            help="Comment ids per batch (default 5000).",
        )

    def handle(self, *args, dry_run=False, batch_size=5000, **options):
        max_id = RhCommentModel.all_objects.aggregate(max_id=Max("id"))["max_id"]
        if max_id is None:
            self.stdout.write("No comments.")
            return

        total = 0
        for id_from in range(0, max_id + 1, batch_size):
            comments = vote_bumped_comments(id_from, id_from + batch_size)
            if dry_run:
                total += comments.count()
            else:
                # update() skips auto_now and signals, so nothing else moves.
                total += comments.update(updated_date=F("created_date"))

        verb = "Would reset" if dry_run else "Reset"
        self.stdout.write(f"{verb} updated_date on {total} comments.")
