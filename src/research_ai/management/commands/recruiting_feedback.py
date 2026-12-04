"""Print the feedback recruiters left in Scientist Finder, newest first.

python manage.py recruiting_feedback            # the last 30 days
python manage.py recruiting_feedback --days 7
"""

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from research_ai.models import RecruitingFeedback


def _about(feedback: RecruitingFeedback) -> str:
    context = feedback.context or {}
    if feedback.openalex_id:
        place = context.get("institution") or "no institution"
        return (
            f"{context.get('name') or feedback.openalex_id} "
            f"({feedback.openalex_id}, rank {context.get('rank')}, {place})"
        )
    if feedback.conversation_id:
        return f"the search ({context.get('people_shown')} people shown)"
    return "the tool"


class Command(BaseCommand):
    help = "Print the feedback recruiters left in Scientist Finder."

    def add_arguments(self, parser):
        parser.add_argument(
            "--days", type=int, default=30, help="How far back to look (default 30)."
        )

    def handle(self, *args, **options):
        since = timezone.now() - timedelta(days=options["days"])
        rows = RecruitingFeedback.objects.filter(updated_date__gte=since).order_by(
            "-updated_date", "-id"
        )
        for feedback in rows:
            search = feedback.conversation_id or "-"
            self.stdout.write(
                f"{feedback.updated_date:%Y-%m-%d %H:%M} user {feedback.user_id} "
                f"search {search}: {_about(feedback)}"
            )
            if feedback.verdict:
                self.stdout.write(f"  verdict: {feedback.get_verdict_display()}")
            if feedback.openalex_id and (feedback.context or {}).get("reason"):
                self.stdout.write(f"  listed because: {feedback.context['reason']}")
            if feedback.comment:
                self.stdout.write(f"  comment: {feedback.comment}")
        self.stdout.write(f"{rows.count()} in the last {options['days']} days.")
