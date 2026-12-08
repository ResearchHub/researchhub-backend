import json
import tempfile
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase

from research_ai.models import (
    ProspectLead,
    ProspectQueryCursor,
    ProspectSeenPost,
    ProspectWatchlistAccount,
)


def _lead(post_id, **overrides):
    return {
        "id": post_id,
        "text": "Someone should fund a trial of this.",
        "created_at": "2026-12-01T00:31:47.000Z",
        "likes": 3,
        "url": f"https://x.com/ex_scientist/status/{post_id}",
        "source": "intent",
        "author": {
            "username": "ex_scientist",
            "name": "Ex Scientist",
            "bio": "Biologist.",
            "followers": 50_000,
            "verified": "none",
        },
        "signal": "wish",
        "confidence": "high",
        "research_area": "ageing",
        "summary": "Wants a trial.",
        "evidence_quote": "fund a trial",
        "author_kind": "scientist",
        "score": 16.7,
        "found_at": "2026-12-07T16:24:31+00:00",
        **overrides,
    }


FOUND = {
    "ex_scientist": {
        "name": "Ex Scientist",
        "followers": 50_000,
        "kind": "scientist",
        "found_by": "intent",
        "found_at": "2026-12-07T16:24:31+00:00",
        "why": "Wants a trial.",
        "post": "https://x.com/ex_scientist/status/11",
    },
    "ex_removed": {
        "name": "Ex Removed",
        "followers": 30_000,
        "kind": "other",
        "found_by": "grok",
        "found_at": "2026-12-07T16:24:31+00:00",
        "why": "Wants a study.",
        "post": "https://x.com/ex_removed/status/12",
    },
}

STATE = {
    "since": {
        "abc123def456": {"id": "2000", "at": 1796681972.1},
        "fedcba654321": {"id": "3000", "at": 1796681972.1},
    },
    "seen": ["11", "13", "14"],
}


class ImportCommandTests(TestCase):
    def setUp(self):
        ProspectWatchlistAccount.all_objects.all().delete()
        self.dir = Path(tempfile.mkdtemp())
        lines = [
            json.dumps(_lead("11", summary="First verdict.")),
            # A lead written by the oldest script runs, without context.
            json.dumps(_lead("12", signal="interest", source="grok")),
            json.dumps(_lead("11", summary="Second verdict.")),
        ]
        (self.dir / "leads.jsonl").write_text("\n".join(lines) + "\n\n")
        (self.dir / "found.json").write_text(json.dumps(FOUND))
        (self.dir / "state.json").write_text(json.dumps(STATE))

    def _import(self):
        out = StringIO()
        call_command(
            "import_prospect_signals",
            str(self.dir / "leads.jsonl"),
            found=str(self.dir / "found.json"),
            state=str(self.dir / "state.json"),
            stdout=out,
        )
        return out.getvalue()

    def test_loads_leads_found_people_and_state(self):
        # Arrange
        ProspectWatchlistAccount.objects.create(
            handle="Ex_Removed", source="found"
        ).delete()
        ProspectQueryCursor.objects.create(
            query_key="fedcba654321",
            newest_id="3500",
            set_at="2026-12-08T00:00:00+00:00",
        )

        # Act
        output = self._import()

        # Assert
        self.assertIn("2 leads created", output)
        lead = ProspectLead.objects.get(post_id="11")
        self.assertEqual(lead.summary, "Second verdict.")
        self.assertIsNone(lead.run)
        self.assertEqual(lead.found_at.isoformat(), "2026-12-07T16:24:31+00:00")
        self.assertIsNone(ProspectLead.objects.get(post_id="12").context)
        account = ProspectWatchlistAccount.objects.get()
        self.assertEqual(
            (account.handle, account.source, account.found_by, account.post_url),
            ("ex_scientist", "found", "intent", "https://x.com/ex_scientist/status/11"),
        )
        self.assertTrue(
            ProspectWatchlistAccount.all_objects.get(handle="Ex_Removed").is_removed
        )
        cursors = dict(
            ProspectQueryCursor.objects.values_list("query_key", "newest_id")
        )
        # A newer cursor of our own is kept.
        self.assertEqual(cursors, {"abc123def456": "2000", "fedcba654321": "3500"})
        self.assertEqual(
            set(ProspectSeenPost.objects.values_list("post_id", flat=True)),
            {"11", "12", "13", "14"},
        )

    def test_a_second_import_changes_nothing(self):
        # Arrange
        self._import()
        lead = ProspectLead.objects.get(post_id="11")
        lead.status = ProspectLead.Status.CONTACTED
        lead.save()

        # Act
        output = self._import()

        # Assert
        self.assertIn("0 leads created", output)
        self.assertIn("0 accounts added", output)
        self.assertIn("0 cursors set", output)
        self.assertIn("0 posts marked seen", output)
        self.assertEqual(ProspectLead.objects.count(), 2)
        self.assertEqual(ProspectLead.objects.get(post_id="11").status, "contacted")
        self.assertEqual(ProspectWatchlistAccount.all_objects.count(), 2)

    def test_leads_alone_can_be_imported(self):
        # Act
        call_command(
            "import_prospect_signals", str(self.dir / "leads.jsonl"), stdout=StringIO()
        )

        # Assert
        self.assertEqual(ProspectLead.objects.count(), 2)
        self.assertFalse(ProspectWatchlistAccount.objects.exists())
        self.assertEqual(ProspectSeenPost.objects.count(), 2)
