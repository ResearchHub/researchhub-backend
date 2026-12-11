"""One prospect signals run, from X's posts to saved leads.

``ProspectRunService.run`` is the worker task's body. It

1. reads X's last week for the watchlist's posts and for intent phrases,
   within ``config.MAX_POSTS_PER_RUN``, each query from where the last run
   left off; and, when the run includes Grok, has Grok search X by meaning
   per topic (all topics at once) and reads the posts it names from X;
2. drops posts already seen and, outside the watchlist, authors with fewer
   than ``config.MIN_FOLLOWERS`` followers;
3. has Claude judge the rest (``ProspectClassifier``);
4. saves the wishes and interest it judged with medium or high confidence as
   leads, and adds their authors from outside the watchlist to it.

Nothing is written until the end, in one transaction: a run that dies leaves
cursors and seen posts as they were, so its posts are read again next time.
A query's cursor moves only when the run read all of its new posts and Claude
judged every one of them worth judging; otherwise the next run reads them
again (seen posts are not judged twice).
Only one run is running at a time, and a run past ``config.RUN_SECONDS``
from when it was asked for has failed.
"""

import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from django.conf import settings
from django.db import IntegrityError, connections, transaction
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from research_ai.models import (
    ProspectLead,
    ProspectQueryCursor,
    ProspectRun,
    ProspectSeenPost,
    ProspectWatchlistAccount,
)
from research_ai.services.prospect_signals import config, posts
from research_ai.services.prospect_signals.account_lookup import (
    ProspectAccountLookupService,
)
from research_ai.services.prospect_signals.classifier import ProspectClassifier
from research_ai.services.prospect_signals.clients import (
    XAI_TICKS_PER_USD,
    GrokClient,
    XClient,
    XError,
    XRateLimitedError,
)
from research_ai.services.prospect_signals.prospect_service import dismissed_people
from research_ai.services.tracing_service import trace_operation

logger = logging.getLogger(__name__)

# Recent search covers 7 days and rejects a since_id older than that.
CURSOR_MAX_AGE = timedelta(days=6)
OUT_OF_TIME = "Ran out of time."
_Status = ProspectRun.Status


class RunOverError(Exception):
    """The run ran out of time or was ended: it writes nothing."""


class RunFailedError(Exception):
    """The run could not be done."""


@dataclass
class _Cursor:
    newest_id: str
    set_at: datetime
    resume_until_id: str = ""
    resume_newest_id: str = ""


@dataclass
class _Collected:
    """What a run read: X's replies, as ``{"source", "query", "response"}``,
    the cursors they moved, how many posts the searches returned, and what
    Grok cost (``None`` unless a Grok search succeeded)."""

    pages: list[dict] = field(default_factory=list)
    cursors: dict[str, _Cursor] = field(default_factory=dict)
    read: int = 0
    grok_cost_usd: Decimal | None = None


def _span(
    cursor: ProspectQueryCursor | None, now: datetime
) -> tuple[str | None, str | None, str | None]:
    """The posts a query's next search is for: newer than the first id and
    older than the second. The third is the newest post of the unfinished
    search this one goes on with. Each is ``None`` when there is none."""
    if cursor is None:
        return None, None, None
    fresh = now - cursor.set_at < CURSOR_MAX_AGE
    since = cursor.newest_id if cursor.newest_id and fresh else None
    if not cursor.resume_until_id:
        return since, None, None
    if now - posts.posted_at(cursor.resume_until_id) < CURSOR_MAX_AGE:
        return since, cursor.resume_until_id, cursor.resume_newest_id
    # What the unfinished search had left is now too old for X to return:
    # that search is over, and the next starts after its newest post.
    newest = cursor.resume_newest_id
    if now - posts.posted_at(newest) < CURSOR_MAX_AGE:
        return newest, None, None
    return None, None, None


def _ended(
    cursor: ProspectQueryCursor | None,
    since: str | None,
    newest: str | None,
    now: datetime,
) -> _Cursor | None:
    """The cursor of a search read to its end, or ``None`` if it stays: a
    search that found nothing new moves it only to close an unfinished one."""
    unfinished = cursor is not None and bool(cursor.resume_until_id)
    newest = newest or (since if unfinished else None)
    if newest and (unfinished or int(newest) > int(since or 0)):
        return _Cursor(newest, now)
    return None


def run_in_parallel(calls: list[Callable]) -> list:
    """Run ``calls`` at once; what each returned or raised, in order."""
    if not calls:
        return []
    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        futures = [pool.submit(_in_thread, call) for call in calls]
        return [future.exception() or future.result() for future in futures]


def _in_thread(call: Callable):
    try:
        return call()
    finally:
        # A pool thread has its own database connection; do not leak it.
        connections.close_all()


def _enqueue_run(run_id: int) -> None:
    # Imported here: ``tasks`` imports this module.
    from research_ai.tasks import run_prospect_signals_task

    run_prospect_signals_task.delay(trigger=ProspectRun.Trigger.MANUAL, run_id=run_id)


class ProspectRunService:
    """Starts and runs prospect signals runs.

    The X and Grok clients default to ones built from ``X_BEARER_TOKEN`` and
    ``XAI_API_KEY``; without the xAI key a run skips Grok. ``run_parallel``
    runs Grok's topics side by side (``run_in_parallel``), and ``enqueue``
    queues a manual run's task.
    """

    def __init__(
        self,
        *,
        x_client: XClient | None = None,
        grok_client: GrokClient | None = None,
        classifier: ProspectClassifier | None = None,
        run_parallel: Callable[[list[Callable]], list] = run_in_parallel,
        enqueue: Callable[[int], None] = _enqueue_run,
    ):
        self._x_client = x_client
        self._grok_client = grok_client
        self._classifier = ProspectClassifier() if classifier is None else classifier
        self._run_parallel = run_parallel
        self._enqueue = enqueue

    # -- starting ----------------------------------------------------------------

    def start(
        self, *, trigger: str, include_grok: bool, user=None
    ) -> tuple[ProspectRun, bool]:
        """A new run, or the one already running; whether it is new. The
        caller runs or queues it."""
        self.fail_stale()
        running = ProspectRun.objects.filter(status=_Status.RUNNING).first()
        if running is not None:
            return running, False
        try:
            with transaction.atomic():
                run = ProspectRun.objects.create(
                    trigger=trigger,
                    include_grok=include_grok,
                    started_by=user,
                    started_at=timezone.now(),
                )
        except IntegrityError:
            # Another start won the race.
            running = ProspectRun.objects.filter(status=_Status.RUNNING).first()
            if running is None:
                raise
            return running, False
        return run, True

    def start_manual(self, user) -> ProspectRun:
        """Start a run without Grok and queue it, or return the one running."""
        run, created = self.start(
            trigger=ProspectRun.Trigger.MANUAL, include_grok=False, user=user
        )
        if created:
            transaction.on_commit(lambda: self._enqueue(run.id))
        return run

    def run_scheduled(self, *, include_grok: bool) -> str | None:
        """Start and run a scheduled run; its status, or ``None`` when there
        is nothing to do: outside production, without an X token, or while
        another run is running."""
        if not (settings.PRODUCTION and settings.X_BEARER_TOKEN):
            return None
        run, created = self.start(
            trigger=ProspectRun.Trigger.SCHEDULE, include_grok=include_grok
        )
        if not created:
            return None
        return self.run(run.id)

    def fail_stale(self) -> int:
        """Fail the runs past their time; how many there were."""
        now = timezone.now()
        return ProspectRun.objects.filter(
            status=_Status.RUNNING,
            started_at__lte=now - timedelta(seconds=config.RUN_SECONDS),
        ).update(status=_Status.FAILED, finished_at=now, error=OUT_OF_TIME)

    def current(self) -> tuple[ProspectRun | None, ProspectRun | None]:
        """The run running, if any, and the latest one done or failed."""
        self.fail_stale()
        running = ProspectRun.objects.filter(status=_Status.RUNNING).first()
        last_finished = (
            ProspectRun.objects.filter(status__in=[_Status.DONE, _Status.FAILED])
            .order_by("-id")
            .first()
        )
        return running, last_finished

    # -- running -----------------------------------------------------------------

    def run(self, run_id: int) -> str:
        """Run the run, unless a worker took it already; its status after."""
        claimed = ProspectRun.objects.filter(
            id=run_id, status=_Status.RUNNING, claimed_at__isnull=True
        ).update(claimed_at=timezone.now())
        if not claimed:
            return self._status(run_id)
        run = ProspectRun.objects.get(id=run_id)
        try:
            with trace_operation("prospect_signals_run", span_type="task"):
                self._run(run)
        except RunOverError:
            self._fail(run_id, OUT_OF_TIME)
        except RunFailedError as exc:
            logger.warning("prospect signals run %s failed: %s", run_id, exc)
            self._fail(run_id, str(exc))
        except Exception as exc:  # noqa: BLE001  # whatever it was, the run failed
            logger.exception("prospect signals run %s failed", run_id)
            self._fail(run_id, f"{type(exc).__name__}: {exc}")
        return self._status(run_id)

    def _run(self, run: ProspectRun) -> None:
        until = run.started_at + timedelta(seconds=config.RUN_SECONDS)
        x_client = self._x()
        # Accounts added since the last run, which the lookup queued when
        # they were added may have missed.
        try:
            ProspectAccountLookupService(x_client).look_up_unchecked()
        except XError as exc:
            logger.warning("prospect signals: account lookup failed: %s", exc)
        handles = list(
            ProspectWatchlistAccount.objects.exclude(
                x_status=ProspectWatchlistAccount.XStatus.NOT_FOUND
            )
            .order_by("id")
            .values_list("handle", flat=True)
        )
        collected = self._collect(x_client, handles)
        grok = self._grok() if run.include_grok else None
        if grok is not None:
            self._collect_grok(run, grok, x_client, collected)
        elif run.include_grok:
            logger.warning("prospect signals: XAI_API_KEY is not set; no Grok")

        read = posts.posts_from_pages(collected.pages)
        seen = self._seen({post["id"] for post in read})
        candidates = [
            post
            for post in read
            if posts.worth_judging(post, seen, config.MIN_FOLLOWERS)
        ]
        verdicts = self._classifier.classify(
            candidates, until=until - timedelta(seconds=config.CLOSING_SECONDS)
        )
        leads = posts.build_leads(candidates, verdicts)
        self._hold_cursors(
            collected, {post["id"] for post in candidates} - set(verdicts)
        )
        # Only judged posts count as seen, so a skipped batch is retried.
        # Posts Grok named whose authors are too small count too: Grok would
        # name them again every run, and X charges for each look.
        judged = {post["id"] for post in candidates}
        newly_seen = set(verdicts) | {
            post["id"]
            for post in read
            if post["source"] == "grok" and post["id"] not in judged
        }
        self._finish(run, until, read, verdicts, leads, newly_seen, collected)

    # -- collecting --------------------------------------------------------------

    def _collect(self, x_client: XClient, handles: list[str]) -> _Collected:
        """Run every query within the run's post budget."""
        queries = [
            ("watchlist", query)
            for query in posts.watchlist_queries(
                handles, list(config.KEYWORDS), config.KEYWORDS_APPLY_TO
            )
        ]
        queries += [
            ("intent", query)
            for query in posts.intent_queries(
                list(config.INTENT_PHRASES),
                list(config.INTENT_CONTEXT),
                config.LANG,
                config.VERIFIED_ONLY,
            )
        ]
        stored = {c.query_key: c for c in ProspectQueryCursor.objects.all()}
        collected = _Collected()
        errors: list[XError] = []
        now = timezone.now()
        for source, query in queries:
            remaining = config.MAX_POSTS_PER_RUN - collected.read
            if remaining <= 0:
                logger.info("prospect signals: post budget spent; skipped a query")
                continue
            cursor = stored.get(posts.query_key(query))
            try:
                self._search(x_client, source, query, cursor, now, remaining, collected)
            except XRateLimitedError as exc:
                errors.append(exc)
                logger.warning("prospect signals: stopping collection: %s", exc)
                break
            except XError as exc:
                errors.append(exc)
                logger.warning("prospect signals: query failed (%s)", exc)
        if errors and not collected.pages:
            raise RunFailedError(f"X refused every query: {errors[-1]}"[:255])
        return collected

    @staticmethod
    def _search(
        x_client: XClient,
        source: str,
        query: str,
        cursor: ProspectQueryCursor | None,
        now: datetime,
        limit: int,
        collected: _Collected,
    ) -> None:
        """Read one query's posts since its cursor into ``collected``.

        X pages newest first, so a search the post budget cuts short still
        has older posts unread. Its cursor stays, and the place it stopped is
        kept: the next run reads on from there, so each run gets further and
        the cursor moves once the search has been read to its end.
        """
        since, until, resumed = _span(cursor, now)
        first = oldest = None
        drained = False
        for page in x_client.search_recent(query, since, limit, until):
            collected.pages.append({"source": source, "query": query, "response": page})
            meta = page.get("meta", {})
            collected.read += meta.get("result_count", 0)
            # The first page read holds the newest post, the last the oldest.
            first = first or meta.get("newest_id")
            oldest = meta.get("oldest_id") or oldest
            drained = not meta.get("next_token")
        newest = resumed or first
        if drained:
            moved = _ended(cursor, since, newest, now)
        elif oldest:
            moved = _Cursor(
                newest_id=since or "",
                set_at=cursor.set_at if since else now,
                resume_until_id=oldest,
                resume_newest_id=newest,
            )
        else:
            moved = None
        if moved is not None:
            collected.cursors[posts.query_key(query)] = moved

    @staticmethod
    def _hold_cursors(collected: _Collected, unjudged: set[str]) -> None:
        """Leave a query's cursor where it was when Claude gave no verdict on
        one of its posts (a failed batch, a rate limit, no time left): the
        next run reads the query again and judges what is not yet seen."""
        if not unjudged:
            return
        for entry in collected.pages:
            key = posts.query_key(entry["query"])
            if key not in collected.cursors:
                continue
            read = {post["id"] for post in entry["response"].get("data", [])}
            if read & unjudged:
                del collected.cursors[key]
                logger.warning(
                    "prospect signals: a query's posts went unjudged; its cursor stays"
                )

    def _collect_grok(
        self,
        run: ProspectRun,
        grok: GrokClient,
        x_client: XClient,
        collected: _Collected,
    ) -> None:
        """Have Grok search X once per topic, then read the posts it names
        from X.

        Grok only points at posts. Their text, author and follower count come
        from X, so that nothing Grok misremembers or makes up reaches a lead.
        """
        # Only a run in which Grok did search counts: one that asked for
        # Grok before the key was set, or whose every topic failed, has no
        # cost recorded and leaves the long first look-back still to do.
        earlier = (
            ProspectRun.objects.filter(
                include_grok=True, status=_Status.DONE, grok_cost_usd__isnull=False
            )
            .exclude(id=run.id)
            .exists()
        )
        days = config.GROK_DAYS if earlier else config.GROK_FIRST_RUN_DAYS
        today = timezone.now()
        bodies = [
            posts.grok_request(topic, days, today) for topic in config.GROK_TOPICS
        ]
        outcomes = self._run_parallel(
            [lambda body=body: grok.post(body) for body in bodies]
        )
        ticks = 0
        searched = False
        named: list[tuple[str, list[str]]] = []
        for topic, outcome in zip(config.GROK_TOPICS, outcomes, strict=True):
            if isinstance(outcome, Exception):
                logger.warning(
                    "prospect signals: Grok search failed (%s): %s", outcome, topic
                )
                continue
            searched = True
            ticks += (outcome.get("usage") or {}).get("cost_in_usd_ticks") or 0
            ids = posts.grok_post_ids(outcome, config.GROK_MAX_POSTS_PER_TOPIC)
            named.append((topic, ids))
        if searched:
            collected.grok_cost_usd = (Decimal(ticks) / XAI_TICKS_PER_USD).quantize(
                Decimal("0.01")
            )
        asked = self._seen({post_id for _, ids in named for post_id in ids})
        for topic, ids in named:
            new = [post_id for post_id in ids if post_id not in asked]
            asked.update(new)
            logger.info(
                "prospect signals: Grok named %d posts, %d new: %s",
                len(ids),
                len(new),
                topic,
            )
            try:
                found = list(x_client.lookup_posts(new))
            except XError as exc:
                logger.warning("prospect signals: post lookup failed (%s)", exc)
                continue
            for page in found:
                collected.pages.append(
                    {"source": "grok", "query": topic, "response": page}
                )

    # -- saving ------------------------------------------------------------------

    def _finish(
        self,
        run: ProspectRun,
        until: datetime,
        read: list[dict],
        verdicts: dict[str, dict],
        leads: list[dict],
        newly_seen: set[str],
        collected: _Collected,
    ) -> None:
        with transaction.atomic():
            run = ProspectRun.objects.select_for_update().get(id=run.id)
            now = timezone.now()
            if run.status != _Status.RUNNING or now >= until:
                raise RunOverError
            existing = set(
                ProspectLead.objects.filter(
                    post_id__in=[lead["id"] for lead in leads]
                ).values_list("post_id", flat=True)
            )
            new_leads = [lead for lead in leads if lead["id"] not in existing]
            dismissed = dismissed_people(
                lead["author"]["username"] for lead in new_leads
            )
            ProspectLead.objects.bulk_create(
                ProspectLead(
                    **lead_fields(lead),
                    found_at=now,
                    run=run,
                    status=(
                        ProspectLead.Status.DISMISSED
                        if lead["author"]["username"].lower() in dismissed
                        else ProspectLead.Status.NEW
                    ),
                )
                for lead in new_leads
            )
            added = add_found_accounts(leads, now)
            _refresh_accounts(read)
            ProspectSeenPost.objects.bulk_create(
                [ProspectSeenPost(post_id=post_id) for post_id in newly_seen],
                ignore_conflicts=True,
            )
            ProspectQueryCursor.objects.bulk_create(
                [
                    ProspectQueryCursor(
                        query_key=key,
                        newest_id=cursor.newest_id,
                        set_at=cursor.set_at,
                        resume_until_id=cursor.resume_until_id,
                        resume_newest_id=cursor.resume_newest_id,
                    )
                    for key, cursor in collected.cursors.items()
                ],
                update_conflicts=True,
                unique_fields=["query_key"],
                update_fields=[
                    "newest_id",
                    "set_at",
                    "resume_until_id",
                    "resume_newest_id",
                    "updated_date",
                ],
            )
            run.status = _Status.DONE
            run.finished_at = now
            run.posts_read = len(read)
            run.posts_judged = len(verdicts)
            run.leads_found = len(new_leads)
            run.wishes_found = sum(lead["signal"] == "wish" for lead in new_leads)
            run.accounts_added = len(added)
            run.grok_cost_usd = collected.grok_cost_usd
            run.save()
        logger.info(
            "prospect signals run %s: %d posts read, %d judged, %d leads, "
            "%d accounts added",
            run.id,
            run.posts_read,
            run.posts_judged,
            run.leads_found,
            run.accounts_added,
        )

    # -- helpers -----------------------------------------------------------------

    def _x(self) -> XClient:
        if self._x_client is not None:
            return self._x_client
        if not settings.X_BEARER_TOKEN:
            raise RunFailedError("X_BEARER_TOKEN is not set")
        return XClient(settings.X_BEARER_TOKEN)

    def _grok(self) -> GrokClient | None:
        if self._grok_client is not None:
            return self._grok_client
        return GrokClient(settings.XAI_API_KEY) if settings.XAI_API_KEY else None

    @staticmethod
    def _seen(post_ids: set[str]) -> set[str]:
        return set(
            ProspectSeenPost.objects.filter(post_id__in=post_ids).values_list(
                "post_id", flat=True
            )
        )

    @staticmethod
    def _fail(run_id: int, error: str) -> None:
        ProspectRun.objects.filter(id=run_id, status=_Status.RUNNING).update(
            status=_Status.FAILED, finished_at=timezone.now(), error=error[:255]
        )

    @staticmethod
    def _status(run_id: int) -> str:
        return ProspectRun.objects.values_list("status", flat=True).get(id=run_id)


def lead_fields(lead: dict) -> dict:
    """A lead's model fields, from a post with its verdict and score, but for
    when and by which run it was found."""
    author = lead["author"]
    created_at = lead.get("created_at")
    return {
        "post_id": lead["id"],
        "url": lead["url"],
        "text": lead["text"],
        "context": lead.get("context"),
        "posted_at": parse_datetime(created_at) if created_at else None,
        "likes": lead.get("likes") or 0,
        "source": lead["source"],
        "author_username": author["username"],
        "author_name": author.get("name") or "",
        "author_bio": author.get("bio") or "",
        "author_followers": author.get("followers") or 0,
        "author_verified": author.get("verified") or "",
        "author_avatar_url": author.get("avatar_url") or "",
        "signal": lead["signal"],
        "confidence": lead["confidence"],
        "research_area": lead.get("research_area") or "",
        "summary": lead.get("summary") or "",
        "evidence_quote": lead.get("evidence_quote") or "",
        "author_kind": lead["author_kind"],
        "score": lead["score"],
    }


def add_found_accounts(
    leads: list[dict], found_at: datetime
) -> list[ProspectWatchlistAccount]:
    """Add to the watchlist the authors of leads from outside it; the
    accounts added.

    Someone who said one thing worth a lead will say another, and a search by
    phrase or by meaning will mostly miss it; reading everything they post
    will not. An account a moderator removed is never added back.
    """
    watched = {
        handle.lower()
        for handle in ProspectWatchlistAccount.all_objects.values_list(
            "handle", flat=True
        )
    }
    added = []
    for lead in leads:
        author = lead["author"]
        handle = author["username"]
        if lead["source"] == "watchlist" or not handle or handle.lower() in watched:
            continue
        watched.add(handle.lower())
        added.append(
            ProspectWatchlistAccount(
                handle=handle,
                name=author.get("name") or "",
                bio=author.get("bio") or "",
                followers=author.get("followers") or 0,
                # They posted the lead, so X knows them.
                x_status=ProspectWatchlistAccount.XStatus.FOUND,
                kind=lead["author_kind"],
                source=ProspectWatchlistAccount.Source.FOUND,
                found_by=lead["source"],
                why=lead.get("summary") or "",
                post_url=lead["url"],
                added_at=found_at,
            )
        )
    return ProspectWatchlistAccount.objects.bulk_create(added)


def _refresh_accounts(read: list[dict]) -> None:
    """Bring watchlist accounts' names, bios and follower counts up to date
    from the posts a run read."""
    authors = {
        post["author"]["username"].lower(): post["author"]
        for post in read
        if post["author"]["username"]
    }
    if not authors:
        return
    changed = []
    accounts = ProspectWatchlistAccount.objects.annotate(
        handle_lower=Lower("handle")
    ).filter(handle_lower__in=authors)
    for account in accounts:
        author = authors[account.handle_lower]
        fields = (
            author.get("name") or account.name,
            author.get("bio") or "",
            author.get("followers") or 0,
            ProspectWatchlistAccount.XStatus.FOUND,
        )
        if fields != (account.name, account.bio, account.followers, account.x_status):
            account.name, account.bio, account.followers, account.x_status = fields
            changed.append(account)
    ProspectWatchlistAccount.objects.bulk_update(
        changed, ["name", "bio", "followers", "x_status"]
    )
