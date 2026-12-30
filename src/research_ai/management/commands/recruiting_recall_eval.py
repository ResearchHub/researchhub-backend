"""
Check whether Scientist Finder finds the people a recruiter's example says it
should (see ``services.recruiting_chat.recall_eval``).

Each case is a JSON file kept outside the repository, since it holds CVs:

    {
      "name": "short-label",
      "message": "what the recruiter typed (may be empty)",
      "files": [{"filename": "jd.pdf", "content_type": "application/pdf",
                 "page_count": 3, "text": "extracted text"}],
      "expected": [{"openalex_id": "A123", "note": "who they are"}]
    }

Each run starts a recruiting chat for --user-id, runs its first turn with the
real model and OpenAlex (it costs what a search costs), reports where each
expected person showed up, and deletes the chat.

Usage:
    python manage.py recruiting_recall_eval cases/*.json --user-id 1
    python manage.py recruiting_recall_eval case.json --user-id 1 --runs 3
"""

import json
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from research_ai.services.recruiting_chat.recall_eval import (
    RecallCase,
    RecruitingRecallEval,
)


class Command(BaseCommand):
    help = "Run Scientist Finder recall cases and report who each search found."

    def add_arguments(self, parser):
        parser.add_argument("cases", nargs="+", help="Case JSON files.")
        parser.add_argument(
            "--user-id",
            type=int,
            required=True,
            help="Account the chats run as; staff, so no free-account limits.",
        )
        parser.add_argument("--runs", type=int, default=1, help="Runs per case.")
        parser.add_argument(
            "--model", default=None, help="Model ref; default model if unset."
        )

    def handle(self, *args, **options):
        user = get_user_model().objects.filter(id=options["user_id"]).first()
        if user is None:
            raise CommandError(f"No user {options['user_id']}.")
        cases = [self._load(path) for path in options["cases"]]
        evaluator = RecruitingRecallEval()
        totals = [0, 0, 0]  # expected people, found by a search, on the list
        for case in cases:
            for run in range(1, options["runs"] + 1):
                result = evaluator.run(case, user, model_ref=options["model"])
                self._report(result, run)
                totals[0] += len(result.sightings)
                totals[1] += result.found
                totals[2] += result.listed
        self.stdout.write(
            f"\nAll runs: {totals[1]}/{totals[0]} expected people returned by a "
            f"search, {totals[2]}/{totals[0]} on the list."
        )

    @staticmethod
    def _load(path: str) -> RecallCase:
        try:
            return RecallCase.from_dict(json.loads(Path(path).read_text()))
        except (OSError, ValueError, KeyError) as exc:
            raise CommandError(f"{path}: {exc}") from exc

    def _report(self, result, run: int) -> None:
        write = self.stdout.write
        write(
            f"\n== {result.case} (run {run}) chat {result.conversation_id}: "
            f"{result.status}, {result.seconds:.0f}s, "
            f"${result.cost_microusd / 1e6:.3f}"
        )
        if result.error:
            write(f"   error: {result.error}")
        for number, search in enumerate(result.searches, start=1):
            write(
                f"   search {number}: {search.arguments.get('keywords')!r} | "
                f"{(search.arguments.get('description') or '')[:160]!r} "
                f"-> {len(search.people)} people"
            )
        for sighting in result.sightings:
            seen = (
                ", ".join(f"search {s} rank {r}" for s, r in sighting.searches)
                or "no search returned them"
            )
            on_list = (
                f"list rank {sighting.list_rank} of {result.list_size}"
                if sighting.list_rank
                else f"not on the list of {result.list_size}"
            )
            write(f"   {sighting.openalex_id}: {seen}; {on_list}")
