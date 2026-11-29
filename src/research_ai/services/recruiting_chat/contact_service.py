"""Email lookups for people on a recruiting list, on request only.

Two ways in, both for extended accounts only (the caller checks; see
``RecruitingPassService.is_extended``):

- ``request_lookup``: one person, from the API. The entry is marked
  ``searching`` and a Celery task (``run_lookup``) does the work; a person
  already being looked up is not queued again, and a user may have at most
  ``MAX_ACTIVE_LOOKUPS_PER_USER`` lookups running at once.
- ``find_emails``: several people, from the agent's ``find_emails`` tool,
  looked up inside the turn with bounded parallelism.

Either way each finished lookup is stored on the entry (``found`` with the
address and its source page, or ``not_found``), the list's version is bumped
and ``LIST_UPDATED`` is published to the chat, as removing a person does. A
lookup that fails is stored as ``not_found``; one refused because the daily AI
budget is spent keeps an address found earlier and is otherwise back to
``none``.
"""

import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import connections, transaction
from django.utils import timezone

from research_ai.models import AgentConversation, RecruitingListEntry
from research_ai.services.notebook_chat.events import ConversationEventPublisher
from research_ai.services.recruiting_chat.contact_lookup import (
    NOT_FOUND,
    ContactLookupRefusedError,
    ContactLookupService,
    ContactQuery,
    ContactResult,
)
from research_ai.services.recruiting_chat.list_service import (
    LIST_UPDATED,
    MAX_EMAIL_LOOKUPS,
    RecruitingListService,
    author_id,
)
from research_ai.services.usage_budget import check_spend_admission

logger = logging.getLogger(__name__)

# A lookup marked searching longer ago than this is taken to have died.
STALE_LOOKUP_AFTER = timedelta(minutes=15)
MAX_PARALLEL_LOOKUPS = 5
# Lookups one user may have searching at once, across chats; bounds how far
# queued lookups can overshoot the daily budget, which counts only spend.
MAX_ACTIVE_LOOKUPS_PER_USER = 10
# The most one find_emails call waits; slower lookups count as not found.
BATCH_TIMEOUT_SECONDS = 10 * 60
_PAPERS = 5
# Stored when a lookup was refused: the person keeps their earlier state.
REFUSED = RecruitingListEntry.EmailStatus.NONE


class EmailLookupBusyError(RuntimeError):
    """The user already has ``MAX_ACTIVE_LOOKUPS_PER_USER`` lookups running."""


def _enqueue_lookup(entry_id: int) -> None:
    # Imported here: ``tasks`` imports this module.
    from research_ai.tasks import find_recruiting_email_task

    find_recruiting_email_task.delay(entry_id)


def contact_query(entry: RecruitingListEntry) -> ContactQuery:
    """What a lookup needs to know about a listed person."""
    works = [work for work in entry.works if isinstance(work, dict)]
    # Corresponding-author papers name the person's own address most often.
    works.sort(key=lambda work: not work.get("corresponding"))
    return ContactQuery(
        openalex_id=entry.openalex_id,
        name=entry.name,
        institution=entry.institution,
        orcid=entry.orcid,
        papers=tuple(
            {
                "title": work.get("title", ""),
                "year": work.get("year"),
                "url": work.get("url", ""),
                "corresponding": bool(work.get("corresponding")),
            }
            for work in works[:_PAPERS]
        ),
    )


class RecruitingContactService:
    """Request, run and store email lookups for a chat's list.

    ``lookup`` finds one address; ``lists`` stores results; ``events``
    publishes ``LIST_UPDATED``; ``enqueue`` queues the worker task for one
    entry id; ``max_parallel`` bounds ``find_emails``.
    """

    def __init__(
        self,
        *,
        lookup: ContactLookupService | None = None,
        list_service: RecruitingListService | None = None,
        events: ConversationEventPublisher | None = None,
        enqueue: Callable[[int], None] | None = None,
        max_parallel: int = MAX_PARALLEL_LOOKUPS,
        batch_timeout_seconds: float = BATCH_TIMEOUT_SECONDS,
    ):
        self._lookup = lookup
        self.lists = RecruitingListService() if list_service is None else list_service
        self.events = ConversationEventPublisher() if events is None else events
        self.enqueue = _enqueue_lookup if enqueue is None else enqueue
        self.max_parallel = max_parallel
        self.batch_timeout_seconds = batch_timeout_seconds

    @property
    def lookup(self) -> ContactLookupService:
        # Built on first use: queueing a lookup needs no search or model client.
        if self._lookup is None:
            self._lookup = ContactLookupService()
        return self._lookup

    # -- one person, from the API -------------------------------------------

    def request_lookup(self, conversation: AgentConversation, openalex_id: str):
        """Queue a lookup for one listed person; their API object, or ``None``.

        ``None`` when they are not on the list. Raises
        ``UsageLimitExceededError`` when the user's daily AI budget is spent,
        and ``EmailLookupBusyError`` when they have too many lookups running.
        """
        check_spend_admission(conversation.user)
        with transaction.atomic():
            # Locking the user makes two requests at once count each other.
            get_user_model().objects.select_for_update().filter(
                id=conversation.user_id
            ).first()
            if (
                self._active_lookups(conversation, openalex_id)
                >= MAX_ACTIVE_LOOKUPS_PER_USER
            ):
                raise EmailLookupBusyError("Too many email lookups are running.")
            started, _skipped = self.lists.begin_email_lookups(
                conversation, [openalex_id], stale_after=STALE_LOOKUP_AFTER
            )
        entry = self._entry(conversation, openalex_id)
        if entry is None:
            return None
        if started:
            self._changed(conversation)
            try:
                self.enqueue(entry.id)
            except Exception:  # noqa: BLE001  # broker clients vary
                logger.exception("could not queue email lookup for entry %s", entry.id)
                self._store(conversation, {entry.openalex_id: ContactResult(NOT_FOUND)})
                entry.refresh_from_db()
        return self.lists.person(entry, self.lists.filters(conversation))

    def run_lookup(self, entry_id: int) -> str | None:
        """The worker task's body: look one person up and store the result."""
        entry = (
            RecruitingListEntry.objects.select_related(
                "recruiting_list__conversation__user"
            )
            .filter(id=entry_id)
            .first()
        )
        if (
            entry is None
            or entry.email_status != RecruitingListEntry.EmailStatus.SEARCHING
        ):
            return None
        conversation = entry.recruiting_list.conversation
        result = self._find(contact_query(entry), conversation.user)
        self._store(conversation, {entry.openalex_id: result})
        return result.status

    # -- several people, from the agent ---------------------------------------

    def find_emails(self, conversation: AgentConversation, openalex_ids) -> dict:
        """Look up the listed people among ``openalex_ids``; the tool result."""
        if not isinstance(openalex_ids, list) or not openalex_ids:
            return {"error": "openalex_ids must be a non-empty list of OpenAlex ids"}
        notes = []
        ids = list(dict.fromkeys(str(value) for value in openalex_ids))
        if len(ids) > MAX_EMAIL_LOOKUPS:
            notes.append(
                f"At most {MAX_EMAIL_LOOKUPS} people per call; the last "
                f"{len(ids) - MAX_EMAIL_LOOKUPS} were not looked up. Call again "
                "for them."
            )
            ids = ids[:MAX_EMAIL_LOOKUPS]
        started, skipped = self.lists.begin_email_lookups(
            conversation, ids, skip_found=True, stale_after=STALE_LOOKUP_AFTER
        )
        statuses = dict(skipped)
        if started:
            self._changed(conversation)
            results = self._find_all(started, conversation.user)
            self._store(conversation, results)
            statuses.update(
                {openalex_id: result.status for openalex_id, result in results.items()}
            )
            refused = sum(1 for r in results.values() if r.status == REFUSED)
            if refused:
                notes.append(
                    f"The daily AI budget ran out, so {refused} lookups did not "
                    "run; the recruiter can try again tomorrow."
                )
        names = dict(
            RecruitingListEntry.objects.filter(
                recruiting_list__conversation=conversation,
                openalex_id__in=[author_id(value) for value in ids],
            ).values_list("openalex_id", "name")
        )
        people = []
        for value in ids:
            openalex_id = author_id(value) or value
            status = statuses.get(openalex_id) or statuses.get(value, "not_on_list")
            people.append(
                {
                    "openalex_id": openalex_id,
                    "name": names.get(openalex_id, ""),
                    "email_status": "none" if status == REFUSED else status,
                }
            )
        result = {
            "found": sum(1 for p in people if p["email_status"] == "found"),
            "not_found": sum(1 for p in people if p["email_status"] == NOT_FOUND),
            "people": people,
            "note": (
                "Found addresses are saved on the list with their source page; "
                "do not repeat them in the reply."
            ),
        }
        if notes:
            result["notes"] = notes
        return result

    def _find_all(self, entries, user) -> dict[str, ContactResult]:
        queries = {entry.openalex_id: contact_query(entry) for entry in entries}
        pool = ThreadPoolExecutor(
            max_workers=max(1, min(self.max_parallel, len(queries)))
        )
        try:
            futures = {
                pool.submit(self._find_in_thread, query, user): openalex_id
                for openalex_id, query in queries.items()
            }
            done, _pending = wait(futures, timeout=self.batch_timeout_seconds)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        results = {openalex_id: ContactResult(NOT_FOUND) for openalex_id in queries}
        for future in done:
            results[futures[future]] = future.result()
        return results

    def _find_in_thread(self, query: ContactQuery, user) -> ContactResult:
        try:
            return self._find(query, user)
        finally:
            # A pool thread has its own database connection; do not leak it.
            connections.close_all()

    def _find(self, query: ContactQuery, user) -> ContactResult:
        try:
            return self.lookup.find(query, user=user)
        except ContactLookupRefusedError:
            return ContactResult(REFUSED)
        except Exception:  # noqa: BLE001  # a failed lookup is "not found"
            logger.exception("email lookup for %s failed", query.openalex_id)
            return ContactResult(NOT_FOUND)

    # -- helpers ----------------------------------------------------------------

    def _store(self, conversation, results: dict[str, ContactResult]) -> None:
        self.lists.store_email_results(conversation, results)
        self._changed(conversation)

    def _changed(self, conversation) -> None:
        self.events.publish(conversation.id, None, LIST_UPDATED)

    @staticmethod
    def _active_lookups(conversation, openalex_id) -> int:
        """The user's lookups still searching, other than this person's."""
        return (
            RecruitingListEntry.objects.filter(
                recruiting_list__conversation__user_id=conversation.user_id,
                email_status=RecruitingListEntry.EmailStatus.SEARCHING,
                email_checked_at__gt=timezone.now() - STALE_LOOKUP_AFTER,
            )
            .exclude(
                recruiting_list__conversation=conversation,
                openalex_id=author_id(openalex_id),
            )
            .count()
        )

    @staticmethod
    def _entry(conversation, openalex_id) -> RecruitingListEntry | None:
        bare = author_id(openalex_id)
        if not bare:
            return None
        return RecruitingListEntry.objects.filter(
            recruiting_list__conversation=conversation, openalex_id=bare
        ).first()
