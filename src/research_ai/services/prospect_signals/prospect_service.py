"""The prospects page's reads and edits: leads and the watchlist."""

import re
from dataclasses import dataclass

from django.db import transaction
from django.db.models import Q, QuerySet
from django.db.models.functions import Lower
from django.utils import timezone

from research_ai.models import ProspectLead, ProspectWatchlistAccount

LEADS_PAGE_SIZE = 50
# X's rule for a handle: 1 to 15 letters, digits and underscores.
HANDLE = re.compile(r"^\w{1,15}$", re.ASCII)
# How many handles one request may add.
MAX_HANDLES_PER_ADD = 500
SORTS = {
    "score": ("-score", "-found_at", "-id"),
    "newest": ("-found_at", "-score", "-id"),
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


class ProspectService:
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
        start = (page - 1) * LEADS_PAGE_SIZE
        return LeadPage(
            count=leads.count(),
            page=page,
            page_size=LEADS_PAGE_SIZE,
            leads=list(leads.order_by(*SORTS[sort])[start : start + LEADS_PAGE_SIZE]),
        )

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
