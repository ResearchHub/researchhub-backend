"""The prospects page's reads and edits: leads, the people who posted them,
and the watchlist.

A person is everyone's leads by one X handle, case ignored. Marking a person
contacted or dismissed marks all their leads; a later lead by someone whose
every lead is dismissed arrives dismissed, while one by someone contacted
arrives new, since they said something else.
"""

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime

from django.db import transaction
from django.db.models import Count, F, Max, Q, QuerySet
from django.db.models.functions import Lower
from django.utils import timezone

from research_ai.models import ProspectLead, ProspectWatchlistAccount

LEADS_PAGE_SIZE = 50
PEOPLE_PAGE_SIZE = 25
# X's rule for a handle: 1 to 15 letters, digits and underscores.
HANDLE = re.compile(r"^\w{1,15}$", re.ASCII)
# How many handles one request may add.
MAX_HANDLES_PER_ADD = 500
SORTS = {
    "score": ("-score", "-found_at", "-id"),
    "newest": ("-found_at", "-score", "-id"),
}
# A person's own leads: best first, or the post made last first, as the
# card shows when each was posted.
PERSON_LEAD_SORTS = {
    "score": SORTS["score"],
    "newest": (F("posted_at").desc(nulls_last=True), "-found_at", "-score", "-id"),
}
PEOPLE_SORTS = {
    "score": ("-best_score", "-newest_found_at", "key"),
    "newest": ("-newest_found_at", "-best_score", "key"),
}


class InvalidHandleError(ValueError):
    """Not an X handle."""


class AccountExistsError(Exception):
    """The handle is on the watchlist already."""


@dataclass(frozen=True)
class LeadPage:
    count: int
    page: int
    page_size: int
    leads: list[ProspectLead]


@dataclass(frozen=True)
class Person:
    """One author's leads that match the filters, in the list's order (best
    or newest first), and when any
    of their leads, matching or not, was last marked contacted."""

    username: str
    leads: list[ProspectLead]
    contacted_at: datetime | None


@dataclass(frozen=True)
class PeoplePage:
    count: int
    page: int
    page_size: int
    people: list[Person]


@dataclass(frozen=True)
class AddedAccounts:
    """What adding a list of handles did: the accounts added, the handles on
    the watchlist already, and the entries that are not X handles."""

    added: list[ProspectWatchlistAccount]
    already_listed: list[str]
    invalid: list[str]


def normalized_handle(handle: str) -> str:
    """The handle without its @, or ``InvalidHandleError``."""
    handle = handle.strip().removeprefix("@")
    if not HANDLE.match(handle):
        raise InvalidHandleError(handle)
    return handle


def _by_person(leads: QuerySet) -> QuerySet:
    return leads.annotate(key=Lower("author_username"))


def dismissed_people(usernames: Iterable[str]) -> set[str]:
    """Those of these handles, lowercased, whose every lead is dismissed."""
    keys = {username.lower() for username in usernames}
    counts = (
        _by_person(ProspectLead.objects.all())
        .filter(key__in=keys)
        .values("key")
        .annotate(
            total=Count("id"),
            dismissed=Count("id", filter=Q(status=ProspectLead.Status.DISMISSED)),
        )
    )
    return {row["key"] for row in counts if row["total"] == row["dismissed"]}


def _queue_account_lookup() -> None:
    # Imported here: ``tasks`` imports the services.
    from research_ai.tasks import look_up_prospect_accounts_task

    look_up_prospect_accounts_task.delay()


class ProspectService:
    """``enqueue_lookup`` queues looking up on X the accounts added by hand."""

    def __init__(self, *, enqueue_lookup: Callable[[], None] = _queue_account_lookup):
        self._enqueue_lookup = enqueue_lookup

    @staticmethod
    def _filtered(*, signal: str, status: str, source: str, query: str) -> QuerySet:
        leads: QuerySet = ProspectLead.objects.all()
        if signal:
            leads = leads.filter(signal=signal)
        if status:
            leads = leads.filter(status=status)
        if source:
            leads = leads.filter(source=source)
        query = query.strip()
        if query:
            leads = leads.filter(
                Q(author_username__icontains=query)
                | Q(author_name__icontains=query)
                | Q(research_area__icontains=query)
                | Q(summary__icontains=query)
            )
        return leads

    def leads(
        self,
        *,
        signal: str = "",
        status: str = "",
        source: str = "",
        query: str = "",
        sort: str = "score",
        page: int = 1,
    ) -> LeadPage:
        leads = self._filtered(signal=signal, status=status, source=source, query=query)
        start = (page - 1) * LEADS_PAGE_SIZE
        return LeadPage(
            count=leads.count(),
            page=page,
            page_size=LEADS_PAGE_SIZE,
            leads=list(leads.order_by(*SORTS[sort])[start : start + LEADS_PAGE_SIZE]),
        )

    def people(
        self,
        *,
        signal: str = "",
        status: str = "",
        source: str = "",
        query: str = "",
        sort: str = "score",
        page: int = 1,
    ) -> PeoplePage:
        """The people with a lead matching the filters, a page at a time,
        ranked by their best or newest matching lead, each person's leads in
        the same order."""
        leads = _by_person(
            self._filtered(signal=signal, status=status, source=source, query=query)
        )
        people = (
            leads.values("key")
            .annotate(best_score=Max("score"), newest_found_at=Max("found_at"))
            .order_by(*PEOPLE_SORTS[sort])
        )
        start = (page - 1) * PEOPLE_PAGE_SIZE
        keys = [row["key"] for row in people[start : start + PEOPLE_PAGE_SIZE]]
        grouped: dict[str, list[ProspectLead]] = {key: [] for key in keys}
        for lead in leads.filter(key__in=keys).order_by(*PERSON_LEAD_SORTS[sort]):
            grouped[lead.key].append(lead)
        contacted = dict(
            _by_person(ProspectLead.objects.all())
            .filter(key__in=keys, status=ProspectLead.Status.CONTACTED)
            .values("key")
            .annotate(at=Max("status_changed_at"))
            .values_list("key", "at")
        )
        return PeoplePage(
            count=people.count(),
            page=page,
            page_size=PEOPLE_PAGE_SIZE,
            people=[
                Person(
                    # The handle as their newest lead spells it.
                    username=max(found, key=lambda lead: lead.found_at).author_username,
                    leads=found,
                    contacted_at=contacted.get(key),
                )
                for key, found in grouped.items()
            ],
        )

    def set_person_status(self, username: str, status: str, user) -> int:
        """Give every lead by this handle the status; how many leads they
        have, 0 for nobody."""
        leads = _by_person(ProspectLead.objects.all()).filter(key=username.lower())
        total = leads.count()
        leads.exclude(status=status).update(
            status=status,
            status_changed_by=user,
            status_changed_at=timezone.now(),
            updated_date=timezone.now(),
        )
        return total

    def set_lead_status(self, lead: ProspectLead, status: str, user) -> ProspectLead:
        if lead.status != status:
            lead.status = status
            lead.status_changed_by = user
            lead.status_changed_at = timezone.now()
            lead.save(
                update_fields=[
                    "status",
                    "status_changed_by",
                    "status_changed_at",
                    "updated_date",
                ]
            )
        return lead

    def watchlist(self) -> list[ProspectWatchlistAccount]:
        return list(ProspectWatchlistAccount.objects.order_by(Lower("handle"), "id"))

    def add_accounts(self, handles: list[str], note: str, user) -> AddedAccounts:
        """Add each handle by hand, in the order given, a repeated one once."""
        result = AddedAccounts(added=[], already_listed=[], invalid=[])
        tried: set[str] = set()
        for raw in handles:
            entry = raw.strip()
            key = entry.removeprefix("@").lower()
            if not key or key in tried:
                continue
            tried.add(key)
            try:
                result.added.append(self.add_account(entry, note, user))
            except InvalidHandleError:
                result.invalid.append(entry)
            except AccountExistsError as error:
                result.already_listed.append(str(error))
        if result.added:
            transaction.on_commit(self._enqueue_lookup)
        return result

    def add_account(self, handle: str, note: str, user) -> ProspectWatchlistAccount:
        """Add the handle by hand, or restore it if it was removed. Raises
        ``InvalidHandleError`` or ``AccountExistsError``."""
        handle = normalized_handle(handle)
        with transaction.atomic():
            account = (
                ProspectWatchlistAccount.all_objects.select_for_update()
                .filter(handle__iexact=handle)
                .first()
            )
            if account is not None and not account.is_removed:
                raise AccountExistsError(account.handle)
            if account is None:
                account = ProspectWatchlistAccount(handle=handle)
            if account.x_status == ProspectWatchlistAccount.XStatus.NOT_FOUND:
                # X did not know it before; it may since have come back.
                account.x_status = ProspectWatchlistAccount.XStatus.UNCHECKED
            account.handle = handle
            account.source = ProspectWatchlistAccount.Source.MANUAL
            account.found_by = ProspectWatchlistAccount.FoundBy.NONE
            account.why = note.strip()
            account.post_url = ""
            account.added_by = user
            account.added_at = timezone.now()
            account.is_removed = False
            account.is_public = True
            account.is_removed_date = None
            account.save()
        return account

    def remove_account(self, account_id: int) -> bool:
        """Remove the account from the watchlist; whether it was on it."""
        account = ProspectWatchlistAccount.objects.filter(id=account_id).first()
        if account is None:
            return False
        account.delete()
        return True
