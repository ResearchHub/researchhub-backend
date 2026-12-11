"""When a filter change refills the list with a background job, and the job's
life: started, cancelled, finished, failed.

A filter change used to be refilled by an agent turn. With
``RESEARCH_AI_RECRUITING_REFILL_JOB`` on for the account, and a brief and
searches the agent saved (``is_possible``), a job does it instead
(``refill_job``), unless nothing needs refilling (``after_apply``).

- **One job per search.** A new filter change, and a message the recruiter
  sends, cancel the one at work; what it added stays. An account has at most
  ``MAX_JOBS_AT_ONCE`` at work and starts at most ``MAX_JOBS_PER_HOUR``.
- **Budget.** A job's model calls spend the daily dollar budget without taking
  a turn; a spent budget skips it.
- **Time.** A job has ``refill_state.JOB_SECONDS`` from when it was asked for.
  Whether it is still at work is worked out from that each time it is read, so
  a dead worker's job shows as failed; ``settle`` then writes that down, when
  the chat or the list is next read or written.
- **Retrying.** A refill that was asked for and not done stays owed (see
  ``refill_state``), and ``retry`` starts it again. Nothing retries by itself.

Locks, in order: the conversation, the user, the list; whoever takes several
takes them in that order (an email lookup takes the last two, a job's writes
the list's alone or the first and the last). Inserting a row that points at the
conversation counts as taking its lock. Whatever changes a job's status holds
the list's lock, which the job's own writes take too (``refill_list``), so a
job that was cancelled writes nothing more. Every change bumps the list's
version and publishes ``LIST_UPDATED``.
"""

import logging
from collections.abc import Callable
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from research_ai.models import (
    AgentConversation,
    AgentExecution,
    RecruitingList,
    RecruitingRefillJob,
)
from research_ai.services.agent_persistence import AgentConversationService
from research_ai.services.notebook_chat.events import ConversationEventPublisher
from research_ai.services.recruiting_chat import refill_state
from research_ai.services.recruiting_chat.filters import SearchFilters
from research_ai.services.recruiting_chat.list_service import (
    LIST_UPDATED,
    RecruitingListService,
)
from research_ai.services.recruiting_chat.refill_state import (
    JOB_SECONDS,
    RefillState,
)
from research_ai.services.usage_budget import (
    UsageLimitExceededError,
    check_spend_admission,
    resolve_ai_tier,
)
from research_ai.services.usage_budget.config import EXTENDED_TIERS

logger = logging.getLogger(__name__)

# What became of a refill, as the API says it.
REFILL_STARTED = "started"  # an agent turn
REFILL_JOB_STARTED = "job_started"
REFILL_NOT_NEEDED = "not_needed"
REFILL_SKIPPED_BUDGET = "skipped_budget"
REFILL_SKIPPED_LIMIT = "skipped_limit"

MODE_PRIVILEGED = "privileged"
MODE_EXTENDED = "extended"
_MODE_TIERS = {
    MODE_PRIVILEGED: frozenset({"privileged"}),
    MODE_EXTENDED: EXTENDED_TIERS,
}

MAX_JOBS_AT_ONCE = 3
MAX_JOBS_PER_HOUR = 60

UPDATED_LINE = "The list is updated for these filters."
SHORT_LINE = "Fewer people fit than you asked for."
TIGHTEST_LINE = " The tightest filter is {filter}."
FAILED_LINE = "Couldn't refill the list."

_Status = RecruitingRefillJob.Status


def _enqueue_job(job_id: int) -> None:
    # Imported here: ``tasks`` imports the job, which imports this module.
    from research_ai.tasks import refill_recruiting_list_task

    refill_recruiting_list_task.delay(job_id)


def closing_line(*, short: bool, tightest: str | None) -> str:
    """The chat line a job that is done leaves."""
    if not short:
        return UPDATED_LINE
    return SHORT_LINE + (TIGHTEST_LINE.format(filter=tightest) if tightest else "")


class RecruitingRefillService:
    """Decides on, starts and ends refill jobs.

    ``enqueue`` queues the worker task for a job id; ``mode`` overrides the
    setting (read on each call when left ``None``).
    """

    def __init__(
        self,
        *,
        list_service: RecruitingListService | None = None,
        events: ConversationEventPublisher | None = None,
        conversations: AgentConversationService | None = None,
        enqueue: Callable[[int], None] | None = None,
        mode: str | None = None,
        tier_resolver: Callable = resolve_ai_tier,
    ):
        self.lists = RecruitingListService() if list_service is None else list_service
        self.events = ConversationEventPublisher() if events is None else events
        self.conversations = (
            AgentConversationService() if conversations is None else conversations
        )
        self.enqueue = _enqueue_job if enqueue is None else enqueue
        self._mode = mode
        self._resolve_tier = tier_resolver

    # -- whether jobs run ------------------------------------------------------

    def is_enabled(self, user) -> bool:
        """Whether jobs refill this account's lists."""
        mode = self._mode or settings.RESEARCH_AI_RECRUITING_REFILL_JOB
        return self._resolve_tier(user).name in _MODE_TIERS.get(mode, ())

    @staticmethod
    def is_possible(conversation: AgentConversation) -> bool:
        """Whether the search has what a job works from."""
        recruiting_list = RecruitingList.objects.filter(
            conversation=conversation
        ).first()
        return recruiting_list is not None and bool(
            recruiting_list.brief and recruiting_list.searches
        )

    def state(self, conversation: AgentConversation) -> RefillState:
        """The list's refill state for its owner."""
        recruiting_list = RecruitingList.objects.filter(
            conversation=conversation
        ).first()
        return refill_state.refill_state(
            recruiting_list, may_retry=self.is_enabled(conversation.user)
        )

    # -- a filter change -------------------------------------------------------

    @staticmethod
    def lock_account(user) -> None:
        """Serialize the account's starts, so each counts the others, and keep
        the order of the locks. The caller is in a transaction and has changed
        or locked no list yet."""
        get_user_model()._default_manager.select_for_update().get(pk=user.pk)

    def begin_change(self, conversation: AgentConversation) -> bool:
        """Cancel the job at work, before a filter change; whether the filters
        in force so far were still waiting for a refill."""
        recruiting_list = self.lists.locked_list(conversation)
        owed = refill_state.is_owed(recruiting_list)
        self._cancel(recruiting_list)
        return owed

    def after_apply(
        self, conversation: AgentConversation, old: SearchFilters, *, owed: bool
    ) -> str:
        """Start a job for the filters now in force, unless none is needed:
        they were refilled before and nothing was typed since, or they only
        narrow ``old`` and the list still has as many people as wanted. With
        ``owed``, ``old`` were never refilled, so narrowing them settles
        nothing.
        """
        recruiting_list = self.lists.locked_list(conversation)
        new = SearchFilters.from_stored(recruiting_list.filters)
        narrowed = not owed and new.narrows(old)
        if self.lists.is_refilled(recruiting_list) or (
            narrowed and self.lists.has_enough(recruiting_list)
        ):
            self.settle_owed(conversation)
            return REFILL_NOT_NEEDED
        try:
            return self._start(recruiting_list)
        except UsageLimitExceededError:
            return REFILL_SKIPPED_BUDGET

    def owe(self, conversation: AgentConversation) -> None:
        """Note that the filters in force wait for a refill nobody is doing."""
        recruiting_list = self.lists.locked_list(conversation)
        self._owe(recruiting_list)
        self._save_change(recruiting_list, "refill_owed_attempt")

    def settle_owed(self, conversation: AgentConversation) -> None:
        """Note that no refill is owed."""
        recruiting_list = self.lists.locked_list(conversation)
        if recruiting_list.refill_owed_attempt is not None:
            recruiting_list.refill_owed_attempt = None
            self._save_change(recruiting_list, "refill_owed_attempt")

    def retry(self, conversation: AgentConversation) -> str:
        """Start the job the list still waits for. Raises
        ``UsageLimitExceededError`` when the daily budget is spent."""
        return self._start(self.lists.locked_list(conversation))

    def _start(self, recruiting_list: RecruitingList) -> str:
        user = recruiting_list.conversation.user
        self._cancel(recruiting_list)
        self._owe(recruiting_list)
        self._save_change(recruiting_list, "refill_owed_attempt")
        check_spend_admission(user)
        if not self._has_room(recruiting_list, user):
            return REFILL_SKIPPED_LIMIT
        job = RecruitingRefillJob.objects.create(
            recruiting_list=recruiting_list,
            filters=recruiting_list.filters,
            started_at=timezone.now(),
        )
        transaction.on_commit(lambda: self._queue(job.id))
        return REFILL_JOB_STARTED

    @staticmethod
    def _owe(recruiting_list: RecruitingList) -> None:
        attempts = AgentExecution.objects.filter(
            conversation_id=recruiting_list.conversation_id
        ).aggregate(latest=Max("attempt"))
        recruiting_list.refill_owed_attempt = attempts["latest"] or 0

    @staticmethod
    def _has_room(recruiting_list: RecruitingList, user) -> bool:
        """Whether the account may start one more job now."""
        now = timezone.now()
        jobs = RecruitingRefillJob.objects.filter(
            recruiting_list__conversation__user_id=user.pk
        )
        at_once = jobs.filter(
            status=_Status.RUNNING,
            started_at__gt=now - timedelta(seconds=JOB_SECONDS),
        )
        lately = jobs.filter(started_at__gt=now - timedelta(hours=1))
        return at_once.count() < MAX_JOBS_AT_ONCE and lately.count() < MAX_JOBS_PER_HOUR

    def _queue(self, job_id: int) -> None:
        """Queue a job, failing it if the broker refuses: nothing would run it."""
        try:
            self.enqueue(job_id)
        except Exception:  # noqa: BLE001  # broker clients vary
            logger.exception("could not queue recruiting refill job %s", job_id)
            self.fail(job_id)

    # -- the end of a job --------------------------------------------------------

    def cancel(self, conversation: AgentConversation) -> None:
        """Stop the list's job, if one is at work. What it added stays. The
        caller is in a transaction and holds the conversation's lock."""
        recruiting_list = (
            RecruitingList.objects.select_for_update()
            .filter(conversation=conversation)
            .first()
        )
        if recruiting_list is not None:
            self._cancel(recruiting_list)

    def _cancel(self, recruiting_list: RecruitingList) -> None:
        job = refill_state.latest_job(recruiting_list)
        if job is not None and job.status == _Status.RUNNING:
            self._end(recruiting_list, job, _Status.CANCELLED)

    def finish(self, job_id: int, *, short: bool, tightest: str | None) -> bool:
        """End a job that is done, with its closing line in the chat; whether
        it was still at work. Nobody's reason is waited for any longer.
        ``short`` says fewer people fit than are wanted."""
        with transaction.atomic():
            conversation, recruiting_list, job = self._locked_job(job_id)
            if not refill_state.is_at_work(recruiting_list, job):
                return False
            recruiting_list.refill_owed_attempt = None
            fields = self.lists.mark_refilled(recruiting_list)
            self._end(
                recruiting_list, job, _Status.DONE, "refill_owed_attempt", *fields
            )
            self.conversations.add_assistant_message(
                conversation, closing_line(short=short, tightest=tightest)
            )
        return True

    def fail(self, job_id: int) -> bool:
        """End a job that could not be done, or ran out of time, with a line in
        the chat; whether it had not ended already."""
        with transaction.atomic():
            conversation, recruiting_list, job = self._locked_job(job_id)
            if job.status != _Status.RUNNING:
                return False
            self._end(recruiting_list, job, _Status.FAILED)
            self.conversations.add_assistant_message(conversation, FAILED_LINE)
        return True

    def settle(self, conversation: AgentConversation) -> None:
        """Write down what time and the chat's turns have decided since: a job
        that ran out of time has failed, and a turn that took over a refill has
        done it or, when it did not go through, left it owed again."""
        recruiting_list = RecruitingList.objects.filter(
            conversation=conversation
        ).first()
        if recruiting_list is None:
            return
        job = refill_state.latest_job(recruiting_list)
        if refill_state.is_lost(job):
            self.fail(job.id)
        if self._ended_takeover(recruiting_list) is not None:
            self._settle_takeover(conversation)

    @staticmethod
    def _ended_takeover(recruiting_list: RecruitingList) -> AgentExecution | None:
        turn = refill_state.takeover_turn(recruiting_list)
        if turn is None:
            return None
        went_through = turn.status == AgentExecution.Status.SUCCEEDED
        return turn if went_through or refill_state.is_stopped(turn) else None

    def _settle_takeover(self, conversation: AgentConversation) -> None:
        with transaction.atomic():
            AgentConversation.objects.select_for_update().get(id=conversation.id)
            recruiting_list = self.lists.locked_list(conversation)
            turn = self._ended_takeover(recruiting_list)
            if turn is None:
                return
            recruiting_list.refill_owed_attempt = (
                turn.attempt if refill_state.is_stopped(turn) else None
            )
            self._save_change(recruiting_list, "refill_owed_attempt")

    # -- helpers -----------------------------------------------------------------

    def _locked_job(self, job_id: int):
        job = RecruitingRefillJob.objects.select_related("recruiting_list").get(
            id=job_id
        )
        conversation = AgentConversation.objects.select_for_update().get(
            id=job.recruiting_list.conversation_id
        )
        recruiting_list = self.lists.locked_list(conversation)
        job.refresh_from_db()
        return conversation, recruiting_list, job

    def _end(
        self,
        recruiting_list: RecruitingList,
        job: RecruitingRefillJob,
        status: str,
        *fields: str,
    ) -> None:
        job.status = status
        job.finished_at = timezone.now()
        job.save(update_fields=["status", "finished_at", "updated_date"])
        self._save_change(recruiting_list, *fields)

    def _save_change(self, recruiting_list: RecruitingList, *fields: str) -> None:
        recruiting_list.version += 1
        recruiting_list.save(update_fields=[*fields, "version", "updated_date"])
        self.events.publish(recruiting_list.conversation_id, None, LIST_UPDATED)
