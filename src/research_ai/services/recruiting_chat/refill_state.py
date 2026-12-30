"""Where a list's refill stands, worked out from the stored rows when read.

A refill is *owed* from the moment a filter change asks for one
(``RecruitingList.refill_owed_attempt``) until a job finishes it, a filter
change needs none, or an agent turn takes over: the agent revises the list, or
the turn started after the refill was asked for goes through. A turn that
fails, is stopped or is rejected leaves it owed.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from django.utils import timezone

from research_ai.models import AgentExecution, RecruitingList, RecruitingRefillJob

# A job's time in all, from when it was asked for.
JOB_SECONDS = 60

IDLE = "idle"
RUNNING = "running"
FAILED = "failed"

_ACTIVE = (AgentExecution.Status.PENDING, AgentExecution.Status.RUNNING)


@dataclass(frozen=True)
class RefillState:
    """``refill`` as the list's API shows it."""

    status: str = IDLE
    can_retry: bool = False

    @property
    def running(self) -> bool:
        return self.status == RUNNING

    def as_dict(self) -> dict:
        return {"status": self.status, "can_retry": self.can_retry}


def expires_at(job: RecruitingRefillJob) -> datetime:
    return job.started_at + timedelta(seconds=JOB_SECONDS)


def is_live(job: RecruitingRefillJob | None, now: datetime | None = None) -> bool:
    """Whether the job is still at work: running, and in time."""
    return (
        job is not None
        and job.status == RecruitingRefillJob.Status.RUNNING
        and (now or timezone.now()) < expires_at(job)
    )


def is_at_work(
    recruiting_list: RecruitingList, job: RecruitingRefillJob | None
) -> bool:
    """Whether the job may still change the list: it is live, and the filters
    it refills under are still in force."""
    return is_live(job) and recruiting_list.filters == job.filters


def is_lost(job: RecruitingRefillJob | None, now: datetime | None = None) -> bool:
    """Whether the job ran out of time without anyone saying so."""
    return (
        job is not None
        and job.status == RecruitingRefillJob.Status.RUNNING
        and not is_live(job, now)
    )


def latest_job(recruiting_list: RecruitingList) -> RecruitingRefillJob | None:
    """The list's current job, or the last one it had."""
    return recruiting_list.refill_jobs.order_by("-id").first()


def latest_turn(recruiting_list: RecruitingList) -> AgentExecution | None:
    return (
        AgentExecution.objects.filter(conversation_id=recruiting_list.conversation_id)
        .order_by("-attempt")
        .first()
    )


def takeover_turn(recruiting_list: RecruitingList) -> AgentExecution | None:
    """The latest agent turn started since the refill became owed, if any."""
    if recruiting_list.refill_owed_attempt is None:
        return None
    turn = latest_turn(recruiting_list)
    if turn is None or turn.attempt <= recruiting_list.refill_owed_attempt:
        return None
    return turn


def is_stopped(turn: AgentExecution) -> bool:
    """Whether the turn ended without going through."""
    return turn.status not in (*_ACTIVE, AgentExecution.Status.SUCCEEDED)


def is_owed(recruiting_list: RecruitingList) -> bool:
    """Whether the filters in force still wait for a refill that no turn has
    taken over."""
    if recruiting_list.refill_owed_attempt is None:
        return False
    turn = takeover_turn(recruiting_list)
    return turn is None or is_stopped(turn)


def refill_state(
    recruiting_list: RecruitingList | None, *, may_retry: bool
) -> RefillState:
    """The list's refill state; ``may_retry`` is whether its owner may start
    one now."""
    if recruiting_list is None:
        return RefillState()
    job = latest_job(recruiting_list)
    if is_live(job):
        return RefillState(status=RUNNING)
    if not may_retry or not is_owed(recruiting_list):
        return RefillState()
    failed = is_lost(job) or (
        job is not None and job.status == RecruitingRefillJob.Status.FAILED
    )
    return RefillState(status=FAILED if failed else IDLE, can_retry=True)


def is_cut_short(recruiting_list: RecruitingList) -> bool:
    """Whether a refill the filters in force asked for has not been done, and
    nothing is doing it."""
    return recruiting_list.refill_owed_attempt is not None and not is_live(
        latest_job(recruiting_list)
    )
