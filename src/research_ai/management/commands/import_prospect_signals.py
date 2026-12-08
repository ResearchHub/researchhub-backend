"""Load what the prospect signals script wrote into the prospects page.

python manage.py import_prospect_signals leads.jsonl
python manage.py import_prospect_signals leads.jsonl \\
    --found watchlist_found.json --state .state.json

Leads, found people, cursors and seen posts are loaded in one transaction;
running it again with the same files changes nothing. A lead's status and a
lead a run found are never changed.
"""

import json
from pathlib import Path

from django.core.management.base import BaseCommand

from research_ai.services.prospect_signals.import_service import (
    ProspectImportService,
)


class Command(BaseCommand):
    help = "Load the prospect signals script's leads, found people and state."

    def add_arguments(self, parser):
        parser.add_argument("leads", type=Path, help="The leads file (JSON lines).")
        parser.add_argument(
            "--found", type=Path, help="The found people file (watchlist_found.json)."
        )
        parser.add_argument("--state", type=Path, help="The state file (.state.json).")

    def handle(self, *args, **options):
        found = options["found"]
        state = options["state"]
        counts = ProspectImportService().run(
            Path(options["leads"]).read_text().splitlines(),
            found=json.loads(Path(found).read_text()) if found else None,
            state=json.loads(Path(state).read_text()) if state else None,
        )
        self.stdout.write(
            f"{counts.leads_created} leads created, {counts.leads_updated} updated; "
            f"{counts.accounts_added} accounts added; {counts.cursors_set} cursors "
            f"set; {counts.posts_seen} posts marked seen."
        )
