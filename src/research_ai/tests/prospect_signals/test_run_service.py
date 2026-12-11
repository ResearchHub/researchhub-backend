from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import anthropic
import httpx
from django.test import TestCase, override_settings
from django.utils import timezone

from research_ai.models import (
    LLMUsageEvent,
    ProspectLead,
    ProspectQueryCursor,
    ProspectRun,
    ProspectSeenPost,
    ProspectWatchlistAccount,
)
from research_ai.services.prospect_signals import config, posts
from research_ai.services.prospect_signals.classifier import (
    ProspectClassifier,
    Verdict,
    Verdicts,
)
from research_ai.services.prospect_signals.clients import XError
from research_ai.services.prospect_signals.run_service import (
    OUT_OF_TIME,
    ProspectRunService,
)
from research_ai.tests.prospect_signals.fakes import (
    FakeClassifier,
    FakeGrok,
    FakeX,
    grok_reply,
    recent_id,
    sequential,
    verdict,
    x_post,
    x_user,
)
from user.tests.helpers import create_random_default_user

INTENT_QUERIES = posts.intent_queries(
    list(config.INTENT_PHRASES), list(config.INTENT_CONTEXT), "en", False
)

USERS = [
    x_user("u1", "ex_funder", 400_000),
    x_user("u2", "ex_scientist", 50_000),
    x_user("u3", "ex_small", 900),
    x_user("u4", "ex_writer", 20_000),
]


def _account(handle, **fields):
    return ProspectWatchlistAccount.objects.create(
        handle=handle, source=fields.pop("source", "manual"), **fields
    )


def _service(x, classifier, grok=None):
    return ProspectRunService(
        x_client=x, grok_client=grok, classifier=classifier, run_parallel=sequential
    )


def _run(service, *, include_grok=False):
    run, _ = service.start(
        trigger=ProspectRun.Trigger.SCHEDULE, include_grok=include_grok
    )
    service.run(run.id)
    run.refresh_from_db()
    return run


def _seen():
    return set(ProspectSeenPost.objects.values_list("post_id", flat=True))


class ProspectRunTestCase(TestCase):
    def setUp(self):
        _account("ex_funder")


class RunTests(ProspectRunTestCase):
    def test_saves_leads_and_what_it_read(self):
        # Arrange
        x = FakeX(
            users=USERS,
            watchlist=[x_post("101", "u1")],
            intent=[x_post("201", "u2"), x_post("202", "u3"), x_post("203", "u4")],
        )
        classifier = FakeClassifier(
            {
                "101": verdict("101", author_kind="funder_or_investor"),
                "201": verdict("201", signal="interest", confidence="medium"),
            }
        )

        # Act
        run = _run(_service(x, classifier))

        # Assert
        self.assertEqual(run.status, ProspectRun.Status.DONE)
        self.assertEqual(
            (run.posts_read, run.posts_judged, run.leads_found, run.wishes_found),
            (4, 3, 2, 1),
        )
        self.assertIsNone(run.grok_cost_usd)
        # The small stranger is neither judged nor seen.
        self.assertCountEqual(classifier.judged, ["101", "201", "203"])
        self.assertEqual(_seen(), {"101", "201", "203"})
        lead = ProspectLead.objects.get(post_id="101")
        self.assertEqual(
            (lead.source, lead.signal, lead.status, lead.run_id),
            ("watchlist", "wish", "new", run.id),
        )
        self.assertEqual(lead.author_username, "ex_funder")
        self.assertEqual(
            lead.author_avatar_url,
            "https://pbs.twimg.com/profile_images/u1/a_bigger.jpg",
        )
        self.assertEqual(lead.url, "https://x.com/ex_funder/status/101")
        self.assertEqual(lead.posted_at.isoformat(), "2026-12-01T10:00:00+00:00")
        # One cursor per query that returned posts: the watchlist's own posts
        # and each intent query.
        intent = posts.intent_queries(
            list(config.INTENT_PHRASES), list(config.INTENT_CONTEXT), "en", False
        )
        self.assertEqual(ProspectQueryCursor.objects.count(), 1 + len(intent))

    def test_saves_post_text_as_its_author_wrote_it(self):
        # Arrange: X escapes &, < and > in post text.
        x = FakeX(
            users=USERS,
            watchlist=[x_post("101", "u1", "Fund R&amp;D on ageing &lt;3")],
        )

        # Act
        _run(_service(x, FakeClassifier({"101": verdict("101")})))

        # Assert
        lead = ProspectLead.objects.get(post_id="101")
        self.assertEqual(lead.text, "Fund R&D on ageing <3")

    def test_found_authors_join_the_watchlist_once(self):
        # Arrange
        x = FakeX(users=USERS, intent=[x_post("201", "u2"), x_post("204", "u2")])
        classifier = FakeClassifier({"201": verdict("201"), "204": verdict("204")})

        # Act
        run = _run(_service(x, classifier))

        # Assert
        self.assertEqual(run.accounts_added, 1)
        account = ProspectWatchlistAccount.objects.get(handle="ex_scientist")
        self.assertEqual(
            (account.source, account.found_by, account.kind, account.followers),
            ("found", "intent", "scientist", 50_000),
        )
        self.assertEqual(account.why, "Wants a trial.")

    def test_a_removed_account_is_not_added_back(self):
        # Arrange
        _account("Ex_Scientist", source="found").delete()
        x = FakeX(users=USERS, intent=[x_post("201", "u2")])

        # Act
        run = _run(_service(x, FakeClassifier({"201": verdict("201")})))

        # Assert
        self.assertEqual((run.leads_found, run.accounts_added), (1, 0))
        self.assertFalse(
            ProspectWatchlistAccount.objects.filter(
                handle__iexact="ex_scientist"
            ).exists()
        )

    def test_a_later_run_neither_reads_nor_judges_a_post_again(self):
        # Arrange
        x = FakeX(users=USERS, watchlist=[x_post("101", "u1")])
        classifier = FakeClassifier({"101": verdict("101")})
        service = _service(x, classifier)
        _run(service)
        x.calls.clear()

        # Act
        run = _run(service)

        # Assert: X is asked only for posts newer than the last one read.
        self.assertEqual(x.searches()[0]["since_id"], "101")
        self.assertEqual((run.posts_read, run.leads_found), (0, 0))
        self.assertEqual(classifier.judged, ["101"])
        self.assertEqual(ProspectLead.objects.count(), 1)

    def test_a_seen_post_is_not_judged_again_once_its_cursor_is_too_old(self):
        # Arrange
        x = FakeX(users=USERS, watchlist=[x_post("101", "u1")])
        classifier = FakeClassifier()
        service = _service(x, classifier)
        _run(service)
        ProspectQueryCursor.objects.update(set_at=timezone.now() - timedelta(days=7))
        x.calls.clear()

        # Act
        run = _run(service)

        # Assert
        self.assertTrue(all("since_id" not in c for c in x.searches()))
        self.assertEqual(run.posts_read, 1)
        self.assertEqual(classifier.judged, ["101"])

    def test_a_post_left_unjudged_is_read_and_judged_next_run(self):
        # Arrange: Claude gives no verdict on 102, as when its batch fails.
        x = FakeX(users=USERS, watchlist=[x_post("101", "u1"), x_post("102", "u1")])
        service = _service(x, FakeClassifier(skip={"102"}))
        _run(service)
        cursors_after_first = ProspectQueryCursor.objects.count()
        x.calls.clear()
        classifier = FakeClassifier({"102": verdict("102")})

        # Act
        run = _run(_service(x, classifier))

        # Assert: the query's cursor stayed, so X returns 102 again.
        self.assertEqual(cursors_after_first, 0)
        self.assertNotIn("since_id", x.searches()[0])
        self.assertEqual(classifier.judged, ["102"])
        self.assertEqual(run.leads_found, 1)
        self.assertEqual(_seen(), {"101", "102"})
        self.assertEqual(ProspectQueryCursor.objects.count(), 1)

    def test_a_query_larger_than_the_budget_is_read_further_each_run(self):
        # Arrange: five posts, two to a page, and a budget of two for every run.
        ids = [recent_id(n) for n in range(1, 6)]
        x = FakeX(users=USERS, watchlist=[x_post(i, "u1") for i in ids], page_size=2)
        judged = []

        # Act
        with patch.object(config, "MAX_POSTS_PER_RUN", 2):
            for _ in range(3):
                classifier = FakeClassifier()
                _run(_service(x, classifier))
                judged.append(classifier.judged)
            x.calls.clear()
            _run(_service(x, FakeClassifier()))

        # Assert: X pages newest first. Each run reads on from where the last
        # stopped, and the cursor moves once the oldest post has been read.
        self.assertEqual([sorted(run) for run in judged], [ids[3:], ids[1:3], ids[:1]])
        cursor = ProspectQueryCursor.objects.get(newest_id=ids[4])
        self.assertEqual((cursor.resume_until_id, cursor.resume_newest_id), ("", ""))
        later = x.searches()[0]
        self.assertEqual(later["since_id"], ids[4])
        self.assertNotIn("until_id", later)

    def test_found_people_are_read_as_watchlist_next_run(self):
        # Arrange
        x = FakeX(users=USERS, intent=[x_post("201", "u2")])
        service = _service(x, FakeClassifier({"201": verdict("201")}))
        _run(service)
        x.watchlist = [x_post("301", "u2")]

        # Act
        _run(service)

        # Assert
        own_posts = x.searches()[-3]["query"]
        self.assertIn("from:ex_funder OR from:ex_scientist", own_posts)
        self.assertIn("301", _seen())

    def test_runs_refresh_account_names_and_followers(self):
        # Arrange
        x = FakeX(users=USERS, watchlist=[x_post("101", "u1")])

        # Act
        _run(_service(x, FakeClassifier()))

        # Assert
        account = ProspectWatchlistAccount.objects.get(handle="ex_funder")
        self.assertEqual((account.name, account.followers), ("Ex Funder", 400_000))

    def test_the_post_budget_stops_further_queries(self):
        # Arrange
        x = FakeX(users=USERS, watchlist=[x_post("101", "u1")])

        # Act
        with patch.object(config, "MAX_POSTS_PER_RUN", 1):
            _run(_service(x, FakeClassifier()))

        # Assert: the replies and intent queries were skipped.
        self.assertEqual(len(x.searches()), 1)

    def test_fails_when_x_refuses_every_query(self):
        # Arrange
        x = FakeX(users=USERS, refuse=XError("HTTP 401: Unauthorized"))

        # Act
        run = _run(_service(x, FakeClassifier()))

        # Assert
        self.assertEqual(run.status, ProspectRun.Status.FAILED)
        self.assertIn("HTTP 401", run.error)
        self.assertIsNotNone(run.finished_at)

    @override_settings(X_BEARER_TOKEN="")
    def test_fails_without_an_x_token(self):
        # Arrange
        service = ProspectRunService(classifier=FakeClassifier())

        # Act
        run = _run(service)

        # Assert
        self.assertEqual(run.status, ProspectRun.Status.FAILED)
        self.assertEqual(run.error, "X_BEARER_TOKEN is not set")

    def test_a_run_out_of_time_writes_nothing(self):
        # Arrange
        x = FakeX(users=USERS, watchlist=[x_post("101", "u1")])
        late = timezone.now() - timedelta(seconds=config.RUN_SECONDS - 60)
        classifier = FakeClassifier({"101": verdict("101")})
        service = _service(x, classifier)
        run, _ = service.start(trigger="schedule", include_grok=False)
        ProspectRun.objects.filter(id=run.id).update(started_at=late)

        # Act: the clock runs out while Claude judges.
        with patch(
            "django.utils.timezone.now",
            return_value=timezone.now() + timedelta(seconds=120),
        ):
            status = service.run(run.id)

        # Assert
        run.refresh_from_db()
        self.assertEqual((status, run.error), ("failed", OUT_OF_TIME))
        self.assertFalse(ProspectLead.objects.exists())
        self.assertFalse(ProspectSeenPost.objects.exists())
        self.assertFalse(ProspectQueryCursor.objects.exists())

    def test_a_claimed_run_is_not_run_twice(self):
        # Arrange
        x = FakeX(users=USERS, watchlist=[x_post("101", "u1")])
        service = _service(x, FakeClassifier())
        run = _run(service)
        x.calls.clear()

        # Act
        status = service.run(run.id)

        # Assert
        self.assertEqual(status, "done")
        self.assertEqual(x.calls, [])


class StartTests(ProspectRunTestCase):
    def test_only_one_run_at_a_time(self):
        # Arrange
        service = _service(FakeX(users=USERS), FakeClassifier())
        first, created = service.start(trigger="schedule", include_grok=True)

        # Act
        second, again = service.start(trigger="manual", include_grok=False)

        # Assert
        self.assertTrue(created)
        self.assertFalse(again)
        self.assertEqual(second.id, first.id)
        self.assertEqual(ProspectRun.objects.count(), 1)

    def test_a_run_past_its_time_has_failed(self):
        # Arrange
        service = _service(FakeX(users=USERS), FakeClassifier())
        stale, _ = service.start(trigger="schedule", include_grok=False)
        ProspectRun.objects.filter(id=stale.id).update(
            started_at=timezone.now() - timedelta(seconds=config.RUN_SECONDS + 1)
        )

        # Act
        running, last_finished = service.current()
        fresh, created = service.start(trigger="manual", include_grok=False)

        # Assert
        self.assertIsNone(running)
        self.assertEqual(last_finished.id, stale.id)
        self.assertEqual(
            (last_finished.status, last_finished.error), ("failed", OUT_OF_TIME)
        )
        self.assertTrue(created)
        self.assertNotEqual(fresh.id, stale.id)

    def test_a_manual_run_is_queued_once_committed(self):
        # Arrange
        queued = []
        user = create_random_default_user("prospect_mod", moderator=True)
        service = ProspectRunService(classifier=FakeClassifier(), enqueue=queued.append)

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            run = service.start_manual(user)
        with self.captureOnCommitCallbacks(execute=True):
            again = service.start_manual(user)

        # Assert
        self.assertEqual(queued, [run.id])
        self.assertEqual(again.id, run.id)
        self.assertEqual(
            (run.trigger, run.include_grok, run.started_by_id),
            ("manual", False, user.id),
        )


def _old_lead(post_id, username, status):
    return ProspectLead.objects.create(
        post_id=post_id,
        url=f"https://x.com/{username}/status/{post_id}",
        text="An earlier wish.",
        source="intent",
        author_username=username,
        signal="wish",
        confidence="high",
        author_kind="scientist",
        score=10.0,
        status=status,
    )


class AccountLookupTests(ProspectRunTestCase):
    def test_a_run_looks_up_new_accounts_once_and_skips_unknown_handles(self):
        # Arrange
        _account("EX_SCIENTIST")
        _account("ex_typo")
        x = FakeX(users=USERS)
        service = _service(x, FakeClassifier())

        # Act
        _run(service)
        _run(service)

        # Assert
        scientist = ProspectWatchlistAccount.objects.get(handle__iexact="ex_scientist")
        self.assertEqual(
            (scientist.handle, scientist.name, scientist.followers, scientist.x_status),
            ("ex_scientist", "Ex Scientist", 50_000, "found"),
        )
        typo = ProspectWatchlistAccount.objects.get(handle="ex_typo")
        self.assertEqual(typo.x_status, "not_found")
        self.assertEqual(len(x.user_lookups()), 1)
        own_posts = x.searches()[-1 - len(INTENT_QUERIES) - 1]["query"]
        self.assertIn("from:ex_funder OR from:ex_scientist", own_posts)
        self.assertNotIn("ex_typo", own_posts)

    def test_a_failed_lookup_leaves_accounts_to_the_next_run(self):
        # Arrange
        x = FakeX(users=USERS, refuse=XError("HTTP 503"))

        # Act
        _run(_service(x, FakeClassifier()))

        # Assert
        account = ProspectWatchlistAccount.objects.get(handle="ex_funder")
        self.assertEqual(account.x_status, "unchecked")

    def test_a_lookup_that_fails_part_way_keeps_the_batches_x_answered(self):
        # Arrange: 101 accounts to look up is two batches; X refuses the second.
        for number in range(100):
            _account(f"ex_typo_{number}")

        class SecondBatchRefused(FakeX):
            def get(self, path, params):
                if path == "users/by" and self.user_lookups():
                    self.calls.append((path, dict(params)))
                    raise XError("HTTP 429")
                return super().get(path, params)

        x = SecondBatchRefused(users=USERS)

        # Act
        _run(_service(x, FakeClassifier()))

        # Assert
        statuses = dict(
            ProspectWatchlistAccount.objects.values_list("handle", "x_status")
        )
        self.assertEqual(statuses["ex_funder"], "found")
        self.assertEqual(statuses["ex_typo_98"], "not_found")
        self.assertEqual(statuses["ex_typo_99"], "unchecked")
        self.assertEqual(len(x.user_lookups()), 2)


class PersonStatusTests(ProspectRunTestCase):
    def test_new_leads_by_a_dismissed_person_arrive_dismissed(self):
        # Arrange
        _old_lead("91", "Ex_Scientist", ProspectLead.Status.DISMISSED)
        _old_lead("92", "ex_writer", ProspectLead.Status.CONTACTED)
        x = FakeX(users=USERS, intent=[x_post("201", "u2"), x_post("203", "u4")])
        classifier = FakeClassifier({"201": verdict("201"), "203": verdict("203")})

        # Act
        _run(_service(x, classifier))

        # Assert: someone contacted who says something new is worth a look.
        statuses = dict(
            ProspectLead.objects.filter(post_id__in=["201", "203"]).values_list(
                "post_id", "status"
            )
        )
        self.assertEqual(statuses, {"201": "dismissed", "203": "new"})


TOPICS = ("topic a", "topic down", "topic b")


@patch.object(config, "GROK_TOPICS", TOPICS)
class GrokTests(ProspectRunTestCase):
    def _x(self):
        return FakeX(
            users=USERS,
            lookup=[x_post("31", "u2"), x_post("32", "u3"), x_post("33", "u4")],
        )

    def _grok(self):
        return FakeGrok(
            {
                "topic a": grok_reply(
                    "https://x.com/a/status/31 https://x.com/b/status/32",
                    ticks=12_340_000_000,
                ),
                "topic b": grok_reply(
                    "https://x.com/b/status/32 https://x.com/c/status/33",
                    ticks=6_130_000_000,
                ),
            }
        )

    def test_grok_posts_are_read_from_x_and_judged(self):
        # Arrange
        ProspectSeenPost.objects.create(post_id="31")
        x, grok = self._x(), self._grok()
        classifier = FakeClassifier({"33": verdict("33")})

        # Act
        run = _run(_service(x, classifier, grok), include_grok=True)

        # Assert: a seen post is not paid for again; a failed topic is skipped.
        self.assertEqual(run.status, "done")
        self.assertEqual(x.lookups(), ["32", "33"])
        self.assertEqual(classifier.judged, ["33"])
        self.assertEqual(run.grok_cost_usd, Decimal("1.85"))
        lead = ProspectLead.objects.get(post_id="33")
        self.assertEqual(lead.source, "grok")
        account = ProspectWatchlistAccount.objects.get(handle="ex_writer")
        self.assertEqual(account.found_by, "grok")
        # The small author's post counts as seen, so Grok's naming it again
        # costs no lookup.
        self.assertEqual(_seen(), {"31", "32", "33"})

    def test_first_grok_run_looks_back_90_days_and_later_ones_3(self):
        # Arrange
        grok = self._grok()
        service = _service(self._x(), FakeClassifier(), grok)
        _run(service, include_grok=False)

        # Act
        _run(service, include_grok=True)
        first = grok.bodies[0]["tools"][0]["from_date"]
        grok.bodies.clear()
        _run(service, include_grok=True)
        later = grok.bodies[0]["tools"][0]["from_date"]

        # Assert
        today = timezone.now()
        self.assertEqual(first, (today - timedelta(days=90)).date().isoformat())
        self.assertEqual(later, (today - timedelta(days=3)).date().isoformat())

    def test_topics_run_in_threads(self):
        # Arrange
        grok = self._grok()
        service = ProspectRunService(
            x_client=self._x(), grok_client=grok, classifier=FakeClassifier()
        )

        # Act
        run = _run(service, include_grok=True)

        # Assert
        self.assertEqual(run.status, "done")
        self.assertEqual(len(grok.bodies), 3)

    @override_settings(XAI_API_KEY="")
    def test_grok_is_skipped_without_a_key(self):
        # Arrange
        service = ProspectRunService(
            x_client=self._x(), classifier=FakeClassifier(), run_parallel=sequential
        )

        # Act
        run = _run(service, include_grok=True)

        # Assert
        self.assertEqual(run.status, "done")
        self.assertIsNone(run.grok_cost_usd)

    def test_the_long_look_back_waits_for_a_run_in_which_grok_searched(self):
        # Arrange: one run without a key, one in which every topic fails.
        x = self._x()
        with override_settings(XAI_API_KEY=""):
            keyless = ProspectRunService(
                x_client=x, classifier=FakeClassifier(), run_parallel=sequential
            )
            _run(keyless, include_grok=True)
        failed = _run(_service(x, FakeClassifier(), FakeGrok({})), include_grok=True)
        grok = self._grok()

        # Act
        _run(_service(x, FakeClassifier(), grok), include_grok=True)

        # Assert
        self.assertEqual(failed.status, "done")
        self.assertIsNone(failed.grok_cost_usd)
        ninety_days_ago = (timezone.now() - timedelta(days=90)).date().isoformat()
        self.assertEqual(grok.bodies[0]["tools"][0]["from_date"], ninety_days_ago)


def _response(*verdicts, stop_reason="end_turn"):
    return SimpleNamespace(
        stop_reason=stop_reason,
        parsed_output=Verdicts(verdicts=[Verdict(**v) for v in verdicts]),
        usage=SimpleNamespace(
            input_tokens=100,
            output_tokens=20,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        ),
    )


class FakeAnthropic:
    """Answers each ``messages.parse`` call with the next outcome."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []
        self.messages = self

    def parse(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _rate_limit():
    request = httpx.Request("POST", "https://bedrock.test")
    return anthropic.RateLimitError(
        "slow down", response=httpx.Response(429, request=request), body=None
    )


class ClassifierTests(TestCase):
    def _posts(self, *ids):
        read = posts.posts_from_pages(
            [
                {
                    "source": "watchlist",
                    "response": {
                        "data": [x_post(i, "u1") for i in ids],
                        "includes": {"users": USERS},
                    },
                }
            ]
        )
        return read

    def test_a_failed_batch_is_tried_once_more(self):
        # Arrange
        client = FakeAnthropic(
            [ValueError("bad output"), _response(verdict("1"), verdict("other"))]
        )
        classifier = ProspectClassifier(client, model_id="test-haiku")

        # Act
        verdicts = classifier.classify(self._posts("1"))

        # Assert: a verdict for a post not asked about is dropped.
        self.assertEqual(list(verdicts), ["1"])
        self.assertEqual(len(client.calls), 2)
        call = client.calls[0]
        self.assertEqual(call["output_format"], Verdicts)
        self.assertIn('"post_id": "1"', call["messages"][0]["content"])
        event = LLMUsageEvent.objects.get()
        self.assertEqual(
            (event.feature, event.model, event.input_tokens, event.user_id),
            ("prospect_signals", "test-haiku", 100, None),
        )

    def test_a_batch_that_fails_twice_is_skipped(self):
        # Arrange
        client = FakeAnthropic(
            [
                _response(stop_reason="max_tokens"),
                _response(stop_reason="max_tokens"),
                _response(verdict("2")),
            ]
        )
        classifier = ProspectClassifier(client, batch_size=1)

        # Act
        verdicts = classifier.classify(self._posts("1", "2"))

        # Assert
        self.assertEqual(list(verdicts), ["2"])

    def test_rate_limits_twice_stop_the_classification(self):
        # Arrange
        client = FakeAnthropic([_rate_limit(), _rate_limit()])
        classifier = ProspectClassifier(client, batch_size=1)

        # Act
        verdicts = classifier.classify(self._posts("1", "2"))

        # Assert
        self.assertEqual(verdicts, {})
        self.assertEqual(len(client.calls), 2)

    def test_no_batch_starts_after_the_deadline(self):
        # Arrange
        client = FakeAnthropic([])

        # Act
        verdicts = ProspectClassifier(client).classify(
            self._posts("1"), until=timezone.now() - timedelta(seconds=1)
        )

        # Assert
        self.assertEqual((verdicts, client.calls), ({}, []))
