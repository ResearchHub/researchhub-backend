from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.utils import timezone
from rest_framework.test import APITestCase

from research_ai.models import ProspectLead, ProspectRun, ProspectWatchlistAccount
from user.tests.helpers import create_random_default_user

BASE = "/api/research_ai/prospects"


def _lead(post_id, **fields):
    defaults = {
        "url": f"https://x.com/ex_author/status/{post_id}",
        "text": "Someone should fund a trial.",
        "source": "intent",
        "author_username": "ex_author",
        "author_name": "Ex Author",
        "author_followers": 20_000,
        "author_verified": "blue",
        "signal": "wish",
        "confidence": "high",
        "research_area": "ageing",
        "summary": "Wants a trial.",
        "evidence_quote": "fund a trial",
        "author_kind": "scientist",
        "score": 15.0,
    }
    return ProspectLead.objects.create(post_id=post_id, **{**defaults, **fields})


class AccessTests(APITestCase):
    def test_refuses_anyone_but_moderators(self):
        # Arrange
        lead = _lead("1")
        self.client.force_authenticate(create_random_default_user("plain"))

        # Act
        responses = [
            self.client.get(f"{BASE}/leads/"),
            self.client.patch(f"{BASE}/leads/{lead.id}/", {"status": "contacted"}),
            self.client.get(f"{BASE}/people/"),
            self.client.patch(f"{BASE}/people/ex_author/", {"status": "contacted"}),
            self.client.get(f"{BASE}/watchlist/"),
            self.client.post(f"{BASE}/watchlist/", {"handle": "ex_new"}),
            self.client.get(f"{BASE}/runs/"),
            self.client.post(f"{BASE}/runs/"),
        ]

        # Assert
        self.assertEqual({r.status_code for r in responses}, {403})

    def test_refuses_anonymous_requests(self):
        # Act
        response = self.client.get(f"{BASE}/leads/")

        # Assert
        self.assertIn(response.status_code, (401, 403))


class ModeratorTestCase(APITestCase):
    def setUp(self):
        self.moderator = create_random_default_user("prospect_mod", moderator=True)
        self.client.force_authenticate(self.moderator)


class LeadTests(ModeratorTestCase):
    def test_lists_leads_best_first_in_the_contract_shape(self):
        # Arrange
        _lead("1", score=12.5)
        best = _lead(
            "2",
            score=17.3,
            context={"kind": "quote", "author": "ex_lab", "text": "A paper."},
        )

        # Act
        response = self.client.get(f"{BASE}/leads/")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {k: response.data[k] for k in ("count", "page", "page_size")},
            {"count": 2, "page": 1, "page_size": 50},
        )
        row = response.json()["results"][0]
        self.assertEqual(row["id"], best.id)
        self.assertEqual(row["post_id"], "2")
        self.assertEqual(row["score"], 17.3)
        self.assertEqual(row["status"], "new")
        self.assertEqual(row["context"]["kind"], "quote")
        self.assertEqual(
            row["author"],
            {
                "username": "ex_author",
                "name": "Ex Author",
                "bio": "",
                "followers": 20_000,
                "verified": "blue",
                "avatar_url": "",
            },
        )
        self.assertEqual(
            set(row),
            {
                "id",
                "post_id",
                "url",
                "text",
                "context",
                "posted_at",
                "found_at",
                "likes",
                "source",
                "signal",
                "confidence",
                "research_area",
                "summary",
                "evidence_quote",
                "author_kind",
                "score",
                "status",
                "author",
            },
        )

    def test_filters_and_searches(self):
        # Arrange
        _lead("1", signal="interest", source="watchlist")
        _lead("2", status="dismissed")
        _lead("3", research_area="Plasma exchange")
        _lead("4", author_username="ex_other", author_name="Other Person")

        # Act
        def ids(query):
            response = self.client.get(f"{BASE}/leads/?{query}")
            return sorted(row["post_id"] for row in response.data["results"])

        # Assert
        self.assertEqual(ids("signal=interest"), ["1"])
        self.assertEqual(ids("status=dismissed"), ["2"])
        self.assertEqual(ids("source=watchlist"), ["1"])
        self.assertEqual(ids("q=PLASMA"), ["3"])
        self.assertEqual(ids("q=other person"), ["4"])
        self.assertEqual(ids("signal=wish&status=new&source=intent"), ["3", "4"])

    def test_sorts_by_when_found(self):
        # Arrange
        now = timezone.now()
        _lead("old", score=20, found_at=now - timedelta(days=2))
        _lead("new", score=10, found_at=now)

        # Act
        by_score = self.client.get(f"{BASE}/leads/")
        newest = self.client.get(f"{BASE}/leads/?sort=newest")

        # Assert
        self.assertEqual(
            [r["post_id"] for r in by_score.data["results"]], ["old", "new"]
        )
        self.assertEqual([r["post_id"] for r in newest.data["results"]], ["new", "old"])

    def test_pages_by_fifty(self):
        # Arrange
        for i in range(51):
            _lead(str(i), score=i)

        # Act
        response = self.client.get(f"{BASE}/leads/?page=2")

        # Assert
        self.assertEqual(response.data["count"], 51)
        self.assertEqual([r["post_id"] for r in response.data["results"]], ["0"])

    def test_rejects_an_unknown_filter_value(self):
        # Act
        response = self.client.get(f"{BASE}/leads/?signal=maybe")

        # Assert
        self.assertEqual(response.status_code, 400)

    def test_changes_a_lead_status(self):
        # Arrange
        lead = _lead("1")

        # Act
        response = self.client.patch(
            f"{BASE}/leads/{lead.id}/", {"status": "contacted"}, format="json"
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "contacted")
        lead.refresh_from_db()
        self.assertEqual(lead.status_changed_by, self.moderator)
        self.assertIsNotNone(lead.status_changed_at)

    def test_status_change_errors(self):
        # Arrange
        lead = _lead("1")

        # Act
        unknown = self.client.patch(
            f"{BASE}/leads/999999/", {"status": "contacted"}, format="json"
        )
        bad = self.client.patch(
            f"{BASE}/leads/{lead.id}/", {"status": "won"}, format="json"
        )

        # Assert
        self.assertEqual((unknown.status_code, bad.status_code), (404, 400))


class PeopleTests(ModeratorTestCase):
    def test_groups_leads_by_person_best_first(self):
        # Arrange
        _lead("1", author_username="ex_author", score=12.0)
        _lead("2", author_username="Ex_Author", score=14.0)
        _lead("3", author_username="ex_funder", score=20.0)
        _lead(
            "4",
            author_username="ex_author",
            score=9.0,
            status="contacted",
            status_changed_at=timezone.now(),
        )

        # Act
        response = self.client.get(f"{BASE}/people/")

        # Assert: the default is every status; the page wants New on its own.
        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.data["count"], response.data["page_size"]), (2, 25))
        people = response.data["results"]
        self.assertEqual([p["username"] for p in people], ["ex_funder", "ex_author"])
        self.assertEqual(set(people[1]), {"username", "contacted_at", "leads"})
        self.assertEqual(
            [lead["post_id"] for lead in people[1]["leads"]], ["2", "1", "4"]
        )
        self.assertIsNotNone(people[1]["contacted_at"])
        self.assertIsNone(people[0]["contacted_at"])

    def test_shows_only_the_leads_that_match_the_filters(self):
        # Arrange
        _lead(
            "1",
            author_username="ex_author",
            status="contacted",
            status_changed_at=timezone.now(),
        )
        _lead("2", author_username="ex_author", research_area="sleep")
        _lead(
            "3", author_username="ex_funder", research_area="sleep", signal="interest"
        )

        # Act
        response = self.client.get(f"{BASE}/people/?status=new&signal=wish&q=sleep")

        # Assert
        people = response.data["results"]
        self.assertEqual(response.data["count"], 1)
        self.assertEqual([lead["post_id"] for lead in people[0]["leads"]], ["2"])
        # A person contacted earlier still says so.
        self.assertIsNotNone(people[0]["contacted_at"])

    def test_sorts_people_by_their_newest_lead_and_pages_by_25(self):
        # Arrange
        for number in range(26):
            _lead(
                str(number),
                author_username=f"ex_{number}",
                found_at=timezone.now() - timedelta(hours=number),
            )

        # Act
        first = self.client.get(f"{BASE}/people/?sort=newest")
        second = self.client.get(f"{BASE}/people/?sort=newest&page=2")

        # Assert
        self.assertEqual(first.data["results"][0]["username"], "ex_0")
        self.assertEqual(len(first.data["results"]), 25)
        self.assertEqual([p["username"] for p in second.data["results"]], ["ex_25"])

    def test_newest_lists_each_persons_posts_newest_first(self):
        # Arrange
        now = timezone.now()
        _lead("1", posted_at=now - timedelta(days=3), score=20.0)
        _lead("2", posted_at=now - timedelta(days=1), score=10.0)
        _lead("3", posted_at=now - timedelta(days=2), score=15.0)

        # Act
        newest = self.client.get(f"{BASE}/people/?sort=newest")
        best = self.client.get(f"{BASE}/people/")

        # Assert
        def post_ids(response):
            return [lead["post_id"] for lead in response.data["results"][0]["leads"]]

        self.assertEqual(post_ids(newest), ["2", "3", "1"])
        self.assertEqual(post_ids(best), ["1", "3", "2"])

    def test_sets_the_status_of_all_a_persons_leads(self):
        # Arrange
        _lead("1", author_username="ex_author")
        _lead("2", author_username="Ex_Author", status="dismissed")
        other = _lead("3", author_username="ex_funder")

        # Act
        response = self.client.patch(
            f"{BASE}/people/EX_AUTHOR/", {"status": "contacted"}, format="json"
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        leads = ProspectLead.objects.filter(author_username__iexact="ex_author")
        self.assertEqual({lead.status for lead in leads}, {"contacted"})
        self.assertEqual({lead.status_changed_by for lead in leads}, {self.moderator})
        other.refresh_from_db()
        self.assertEqual(other.status, "new")

    def test_person_status_errors(self):
        # Arrange
        _lead("1", author_username="ex_author")

        # Act
        unknown = self.client.patch(
            f"{BASE}/people/ex_nobody/", {"status": "contacted"}, format="json"
        )
        bad = self.client.patch(
            f"{BASE}/people/ex_author/", {"status": "lost"}, format="json"
        )

        # Assert
        self.assertEqual((unknown.status_code, bad.status_code), (404, 400))


class WatchlistTests(ModeratorTestCase):
    def test_lists_accounts_by_handle_ignoring_case(self):
        # Arrange
        ProspectWatchlistAccount.objects.create(handle="beta", source="manual")
        ProspectWatchlistAccount.objects.create(
            handle="Alpha",
            source="found",
            found_by="grok",
            kind="scientist",
            why="Wants a trial.",
            post_url="https://x.com/Alpha/status/1",
        )
        ProspectWatchlistAccount.objects.create(handle="gone", source="manual").delete()

        # Act
        response = self.client.get(f"{BASE}/watchlist/")

        # Assert
        self.assertEqual(response.status_code, 200)
        rows = response.data["results"]
        self.assertEqual([r["handle"] for r in rows], ["Alpha", "beta"])
        self.assertEqual(
            set(rows[0]),
            {
                "id",
                "handle",
                "name",
                "bio",
                "followers",
                "x_status",
                "kind",
                "source",
                "found_by",
                "why",
                "post_url",
                "added_at",
            },
        )
        self.assertEqual((rows[0]["found_by"], rows[1]["found_by"]), ("grok", ""))

    def test_adds_a_list_of_handles_by_hand(self):
        # Act
        response = self.client.post(
            f"{BASE}/watchlist/",
            {"handles": [" @ex_new ", "ex_other"], "note": "Met at a conference."},
            format="json",
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        added = response.data["added"]
        self.assertEqual([a["handle"] for a in added], ["ex_new", "ex_other"])
        self.assertEqual(
            (added[0]["source"], added[0]["why"]), ("manual", "Met at a conference.")
        )
        self.assertEqual(
            (response.data["already_listed"], response.data["invalid"]), ([], [])
        )
        account = ProspectWatchlistAccount.objects.get(handle="ex_new")
        self.assertEqual(account.added_by, self.moderator)
        self.assertEqual(added[0]["x_status"], "unchecked")

    @patch("research_ai.tasks.look_up_prospect_accounts_task")
    def test_queues_one_x_lookup_when_accounts_are_added(self, task):
        # Arrange
        ProspectWatchlistAccount.objects.create(handle="ex_funder", source="found")

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                f"{BASE}/watchlist/", {"handles": ["ex_a", "ex_b"]}, format="json"
            )
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                f"{BASE}/watchlist/", {"handles": ["ex_funder"]}, format="json"
            )

        # Assert: nothing added, nothing to look up.
        task.delay.assert_called_once_with()

    def test_restoring_an_account_x_did_not_know_looks_it_up_again(self):
        # Arrange
        account = ProspectWatchlistAccount.objects.create(
            handle="ex_typo", source="manual", x_status="not_found"
        )
        account.delete()

        # Act
        response = self.client.post(
            f"{BASE}/watchlist/", {"handles": ["ex_typo"]}, format="json"
        )

        # Assert
        self.assertEqual(response.data["added"][0]["x_status"], "unchecked")

    def test_adds_what_it_can_and_says_what_it_left_out(self):
        # Arrange
        ProspectWatchlistAccount.objects.create(handle="Ex_Funder", source="found")
        handles = [
            "ex_new",
            "ex_funder",
            "has space",
            "@EX_NEW",
            "a" * 16,
            "dash-ed",
            "@",
            "",
        ]

        # Act
        response = self.client.post(
            f"{BASE}/watchlist/", {"handles": handles}, format="json"
        )

        # Assert: a handle given twice is added once, whatever its case.
        self.assertEqual(response.status_code, 200)
        self.assertEqual([a["handle"] for a in response.data["added"]], ["ex_new"])
        self.assertEqual(response.data["already_listed"], ["Ex_Funder"])
        self.assertEqual(response.data["invalid"], ["has space", "a" * 16, "dash-ed"])
        self.assertEqual(ProspectWatchlistAccount.objects.count(), 2)

    def test_refuses_a_body_without_handles(self):
        # Act
        responses = [
            self.client.post(f"{BASE}/watchlist/", body, format="json")
            for body in ({}, {"handles": []}, {"handles": "ex_new"}, {"handle": "ex"})
        ]

        # Assert
        self.assertEqual({r.status_code for r in responses}, {400})
        self.assertEqual(ProspectWatchlistAccount.objects.count(), 0)

    def test_removes_and_restores_an_account(self):
        # Arrange
        account = ProspectWatchlistAccount.objects.create(
            handle="ex_funder", source="found", found_by="intent"
        )

        # Act
        removed = self.client.delete(f"{BASE}/watchlist/{account.id}/")
        again = self.client.delete(f"{BASE}/watchlist/{account.id}/")
        listed = self.client.get(f"{BASE}/watchlist/")
        restored = self.client.post(
            f"{BASE}/watchlist/", {"handles": ["Ex_Funder"]}, format="json"
        )

        # Assert
        self.assertEqual((removed.status_code, again.status_code), (204, 404))
        self.assertEqual(listed.data["results"], [])
        self.assertEqual(restored.status_code, 200)
        self.assertEqual(restored.data["added"][0]["id"], account.id)
        self.assertEqual(restored.data["added"][0]["source"], "manual")
        self.assertEqual(ProspectWatchlistAccount.all_objects.count(), 1)

    def test_delete_of_an_unknown_account_is_404(self):
        # Act
        response = self.client.delete(f"{BASE}/watchlist/999999/")

        # Assert
        self.assertEqual(response.status_code, 404)


class RunTests(ModeratorTestCase):
    def test_shows_no_runs(self):
        # Act
        response = self.client.get(f"{BASE}/runs/")

        # Assert
        self.assertEqual(response.data, {"running": None, "last_finished": None})

    def test_shows_the_running_run_and_the_last_finished(self):
        # Arrange
        now = timezone.now()
        ProspectRun.objects.create(
            trigger="schedule", status="done", started_at=now, finished_at=now
        )
        last = ProspectRun.objects.create(
            trigger="schedule",
            status="failed",
            include_grok=True,
            started_at=now,
            finished_at=now,
            grok_cost_usd=Decimal("18.47"),
            error="Ran out of time.",
        )
        running = ProspectRun.objects.create(trigger="manual", started_at=now)

        # Act
        response = self.client.get(f"{BASE}/runs/")

        # Assert
        body = response.json()
        self.assertEqual(body["running"]["id"], running.id)
        self.assertIsNone(body["running"]["finished_at"])
        self.assertEqual(body["last_finished"]["id"], last.id)
        self.assertEqual(body["last_finished"]["grok_cost_usd"], "18.47")
        self.assertEqual(
            set(body["last_finished"]),
            {
                "id",
                "status",
                "trigger",
                "include_grok",
                "started_at",
                "finished_at",
                "posts_read",
                "posts_judged",
                "leads_found",
                "wishes_found",
                "accounts_added",
                "grok_cost_usd",
                "error",
            },
        )

    def test_starts_a_manual_run_once(self):
        # Arrange
        with patch("research_ai.tasks.run_prospect_signals_task.delay") as delay:
            # Act
            with self.captureOnCommitCallbacks(execute=True):
                first = self.client.post(f"{BASE}/runs/")
            with self.captureOnCommitCallbacks(execute=True):
                second = self.client.post(f"{BASE}/runs/")

        # Assert
        self.assertEqual((first.status_code, second.status_code), (202, 202))
        run = first.data["run"]
        self.assertEqual(
            (run["status"], run["trigger"], run["include_grok"]),
            ("running", "manual", False),
        )
        self.assertEqual(second.data["run"]["id"], run["id"])
        delay.assert_called_once_with(trigger="manual", run_id=run["id"])
