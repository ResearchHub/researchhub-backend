"""The job that refills a recruiting list after a filter change.

``RecruitingRefillJobService.run`` is the worker task's body. It

1. reruns the searches the agent saved, in parallel, under the filters now in
   force, and keeps whom they find as candidates (it never makes a search up);
2. asks the model once whom of them, and of the people hidden earlier who pass
   again and need a recheck, to add and where, and puts those on the list;
3. has the model write the reasons of the people on the list who have none, a
   few people a call and several calls at a time, trying a person twice. Who
   still has none is left for the agent's next turn.

Every step writes through ``refill_list``, which refuses once the job is over;
the job then stops where it is. Waiting on a search or a model never takes
longer than the job has left (``refill_state.JOB_SECONDS`` from when it was
asked for): a call that is not back by then is given up on, though what it
spends is still recorded. A job that could not pick anyone fails.
"""

import logging
import time
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass, field
from itertools import zip_longest

from django.db import connections
from django.utils import timezone

from research_ai.models import AgentConversation, RecruitingRefillJob
from research_ai.services.notebook_chat.events import ConversationEventPublisher
from research_ai.services.notebook_chat.people_search_tools import (
    MAX_PEOPLE,
    PeopleSearchToolset,
    tightest_rules,
)
from research_ai.services.recruiting_chat import refill_state
from research_ai.services.recruiting_chat.filters import FilterCheck, SearchFilters
from research_ai.services.recruiting_chat.list_service import (
    LIST_UPDATED,
    MAX_LIST_PEOPLE,
    MAX_SAVED_SEARCHES,
    RecruitingListService,
    author_id,
    people_wanted,
)
from research_ai.services.recruiting_chat.refill_list import (
    MAX_CANDIDATES,
    Material,
    RefillListService,
)
from research_ai.services.recruiting_chat.refill_model import RefillModel
from research_ai.services.recruiting_chat.refill_service import (
    RecruitingRefillService,
)
from utils.openalex import OpenAlex

logger = logging.getLogger(__name__)

# The searches' share of the job's time; the pick and the reasons need theirs.
SEARCH_SECONDS = 30.0
# Kept back to write down how the job ended.
CLOSING_SECONDS = 2.0
# With less than this left, no reasons are asked for.
MIN_REASONS_SECONDS = 3.0
REASONS_PER_CALL = 5
MAX_PARALLEL_CALLS = 5
REASON_ATTEMPTS = 2
# Author record fields a list row needs beyond find_people's own: the filters'
# and the past institutions.
_AUTHOR_FIELDS = ("counts_by_year", "affiliations")


class RefillJobOverError(Exception):
    """The job was cancelled, or is stale: it stops where it is."""


class RefillFailedError(Exception):
    """The job could not be done."""


@dataclass
class _Found:
    """What one rerun of a search came back with."""

    people: list[dict]
    shortfall: Counter


@dataclass
class _Run:
    """One run of a job: what it has gathered, and how long each phase took."""

    job: RecruitingRefillJob
    conversation: AgentConversation
    check: FilterCheck | None
    shortfall: Counter = field(default_factory=Counter)
    added: int = 0
    milliseconds: dict[str, int] = field(default_factory=dict)

    def at_work(self, lists: RefillListService) -> Callable[[], bool]:
        return lambda: lists.is_at_work(self.job.id)


def run_in_threads(calls: list[Callable], timeout: float) -> Iterator:
    """Run ``calls`` at once, at most ``MAX_PARALLEL_CALLS`` at a time, and
    yield what each returned or raised as it comes; whatever is not back within
    ``timeout`` seconds is given up on."""
    if not calls or timeout <= 0:
        return
    pool = ThreadPoolExecutor(max_workers=min(len(calls), MAX_PARALLEL_CALLS))
    try:
        futures = [pool.submit(_in_thread, call) for call in calls]
        for future in as_completed(futures, timeout=timeout):
            yield future.exception() or future.result()
    except TimeoutError:
        logger.warning("recruiting refill: gave up on calls not back in time")
    finally:
        # Not waited for: a call may outlast the job.
        pool.shutdown(wait=False, cancel_futures=True)


def _in_thread(call: Callable):
    try:
        return call()
    finally:
        # A pool thread has its own database connection; do not leak it.
        connections.close_all()


class RecruitingRefillJobService:
    """Runs one job. Every collaborator is injectable; ``run_calls`` runs calls
    side by side within a time limit (``run_in_threads``)."""

    def __init__(
        self,
        *,
        list_service: RecruitingListService | None = None,
        refill_lists: RefillListService | None = None,
        refills: RecruitingRefillService | None = None,
        model: RefillModel | None = None,
        oa_client: OpenAlex | None = None,
        events: ConversationEventPublisher | None = None,
        run_calls: Callable[[list[Callable], float], Iterator] = run_in_threads,
    ):
        self._lists = RecruitingListService() if list_service is None else list_service
        self._refill_lists = (
            RefillListService(list_service=self._lists)
            if refill_lists is None
            else refill_lists
        )
        self._events = ConversationEventPublisher() if events is None else events
        self._refills = (
            RecruitingRefillService(list_service=self._lists, events=self._events)
            if refills is None
            else refills
        )
        self._model = RefillModel() if model is None else model
        self._oa_client = oa_client
        self._run_calls = run_calls

    def run(self, job_id: int) -> str:
        """Run the job, unless it was run or is over; its status afterwards."""
        now = timezone.now()
        claimed = RecruitingRefillJob.objects.filter(
            id=job_id,
            status=RecruitingRefillJob.Status.RUNNING,
            claimed_at__isnull=True,
        ).update(claimed_at=now)
        if not claimed:
            return self._status(job_id)
        job = RecruitingRefillJob.objects.select_related(
            "recruiting_list__conversation__user"
        ).get(id=job_id)
        filters = SearchFilters.from_stored(job.filters)
        run = _Run(
            job=job,
            conversation=job.recruiting_list.conversation,
            check=None if filters.is_empty else FilterCheck(filters),
        )
        try:
            self._refill(run)
        except RefillJobOverError:
            # Says so only of a job that is stale, not of a cancelled one.
            self._refills.fail(job_id)
        except RefillFailedError as exc:
            logger.warning("recruiting refill job %s failed: %s", job_id, exc)
            self._refills.fail(job_id)
        except Exception:  # noqa: BLE001  # whatever it was, the job failed
            logger.exception("recruiting refill job %s failed", job_id)
            self._refills.fail(job_id)
        status = self._status(job_id)
        self._log(run, status)
        return status

    def _refill(self, run: _Run) -> None:
        with _timed(run, "search"):
            found = self._search(run)
        with _timed(run, "pick"):
            material = self._pick(run, found)
        # Decided now: whom the recruiter removes by hand later fitted too.
        short = len(material.listed) + run.added < material.wanted
        with _timed(run, "reasons"):
            self._write_reasons(run, material)
        tightest = tightest_rules(run.shortfall, run.check) if run.check else None
        if not self._refills.finish(run.job.id, short=short, tightest=tightest):
            raise RefillJobOverError

    # -- searching ---------------------------------------------------------------

    def _search(self, run: _Run) -> list[str]:
        """Rerun the saved searches and keep whom they find; their ids."""
        searches = run.job.recruiting_list.searches[:MAX_SAVED_SEARCHES]
        known = self._refill_lists.known_ids(run.job)
        client = self._oa_client or OpenAlex()
        # Enough that the people already known cannot crowd out the new ones.
        enough = min(MAX_PEOPLE, len(known) + people_wanted(run.job.recruiting_list))
        calls = [
            lambda search=search: self._rerun(client, run.check, search, enough)
            for search in searches
        ]
        timeout = min(SEARCH_SECONDS, self._time_left(run))
        found = []
        for outcome in self._run_calls(calls, timeout):
            if isinstance(outcome, _Found):
                found.append(outcome)
            else:
                self._log_failure(run, "search", outcome)
        if not found:
            raise RefillFailedError("no search went through")
        for outcome in found:
            run.shortfall.update(outcome.shortfall)
        people = _merged([outcome.people for outcome in found], known)
        recorded = self._refill_lists.record_candidates(run.job, people)
        if recorded is None:
            raise RefillJobOverError
        return recorded

    @staticmethod
    def _rerun(
        client: OpenAlex, check: FilterCheck | None, search: dict, enough: int
    ) -> _Found:
        people: list[dict] = []
        toolset = PeopleSearchToolset(
            oa_client=client,
            people_sink=people.extend,
            people_filter=lambda: check,
            author_fields=_AUTHOR_FIELDS,
            report_pool_size=False,
        )
        wanted = max(search.get("max_people") or 0, enough)
        result = toolset.find_people({**search, "max_people": wanted})
        if "error" in result:
            raise RefillFailedError(result["error"])
        return _Found(people, toolset.shortfall)

    # -- picking -----------------------------------------------------------------

    def _pick(self, run: _Run, found: list[str]) -> Material:
        """Have the model pick people and put them on the list."""
        material = self._refill_lists.material(run.job, found)
        if material is None:
            raise RefillJobOverError
        if not material.offered or len(material.listed) >= MAX_LIST_PEOPLE:
            return material
        calls = [
            lambda: self._model.pick(
                run.conversation, material, run.at_work(self._refill_lists)
            )
        ]
        outcome = next(self._run_calls(calls, self._time_left(run)), None)
        if not self._refill_lists.is_at_work(run.job.id):
            raise RefillJobOverError
        if not isinstance(outcome, list):
            if outcome is not None:
                self._log_failure(run, "pick", outcome)
            raise RefillFailedError("the pick did not go through")
        added = self._refill_lists.place(run.job, material, outcome)
        self._changed(run, added)
        run.added = len(added)
        return material

    # -- reasons -----------------------------------------------------------------

    def _write_reasons(self, run: _Run, material: Material) -> None:
        for _attempt in range(REASON_ATTEMPTS):
            people = self._refill_lists.without_reason(run.job)
            time_left = self._time_left(run)
            if not people or time_left < MIN_REASONS_SECONDS:
                return
            calls = [
                lambda batch=people[i : i + REASONS_PER_CALL]: self._model.reasons(
                    run.conversation, material, batch, run.at_work(self._refill_lists)
                )
                for i in range(0, len(people), REASONS_PER_CALL)
            ]
            for outcome in self._run_calls(calls, time_left):
                if isinstance(outcome, dict):
                    written = self._refill_lists.write_reasons(run.job, outcome)
                    self._changed(run, written)
                else:
                    self._log_failure(run, "reasons", outcome)

    # -- helpers -----------------------------------------------------------------

    def _changed(self, run: _Run, ids: list[str] | None) -> None:
        """Tell the page of a write; a refused one ends the run."""
        if ids is None:
            raise RefillJobOverError
        if ids:
            self._events.publish(run.conversation.id, None, LIST_UPDATED)

    @staticmethod
    def _log_failure(run: _Run, phase: str, error: object) -> None:
        # The type only: a message could quote the search or a person.
        logger.warning(
            "recruiting refill job %s: a %s call failed (%s)",
            run.job.id,
            phase,
            type(error).__name__,
        )

    @staticmethod
    def _time_left(run: _Run) -> float:
        left = refill_state.expires_at(run.job) - timezone.now()
        return left.total_seconds() - CLOSING_SECONDS

    @staticmethod
    def _status(job_id: int) -> str:
        return RecruitingRefillJob.objects.values_list("status", flat=True).get(
            id=job_id
        )

    @staticmethod
    def _log(run: _Run, status: str) -> None:
        waited = run.job.claimed_at - run.job.started_at
        logger.info(
            "recruiting refill job %s: %s (queued_ms=%d, search_ms=%s, pick_ms=%s, "
            "reasons_ms=%s, added=%d)",
            run.job.id,
            status,
            waited.total_seconds() * 1000,
            run.milliseconds.get("search", "-"),
            run.milliseconds.get("pick", "-"),
            run.milliseconds.get("reasons", "-"),
            run.added,
        )


@contextmanager
def _timed(run: _Run, phase: str) -> Iterator[None]:
    """Note how long the block took as one of the run's phases."""
    started = time.monotonic()
    try:
        yield
    finally:
        run.milliseconds[phase] = round((time.monotonic() - started) * 1000)


def _merged(results: list[list[dict]], known: set[str]) -> list[dict]:
    """The people of several searches, taking each one's best in turn, without
    anyone twice or in ``known``; at most ``MAX_CANDIDATES``."""
    merged: dict[str, dict] = {}
    for row in zip_longest(*results):
        for person in row:
            openalex_id = author_id((person or {}).get("openalex_id"))
            if openalex_id and openalex_id not in known:
                merged.setdefault(openalex_id, person)
    return list(merged.values())[:MAX_CANDIDATES]
