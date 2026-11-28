"""The one ranked list of researchers a recruiting chat builds.

Who may be on it is the server's rule, not the model's:

- A person can be added only if ``find_people`` returned them in this chat,
  in this turn or an earlier one. ``record_candidates`` keeps every person a
  search returns (``RecruitingCandidate``), so the rule holds across turns
  although a turn's toolset lives for that turn only.
- Name, institution, country, ORCID, metrics and papers are copied from that
  record. The model supplies only the OpenAlex id, the order, and a one-line
  reason; anything else it sends is ignored.
- A person the user removed by hand stays removed: the row is soft-deleted
  and the agent's attempts to add them back are refused with a note.

Every change bumps ``RecruitingList.version`` so a client knows to refetch,
including an email lookup starting or finishing (``begin_email_lookups``,
``store_email_results``; the lookup itself is ``contact_service``'s).
"""

import csv
import io
import json
import re
from datetime import timedelta
from typing import TYPE_CHECKING

from django.db import transaction
from django.utils import timezone

from research_ai.models import (
    AgentConversation,
    RecruitingCandidate,
    RecruitingList,
    RecruitingListEntry,
)

if TYPE_CHECKING:
    from research_ai.services.recruiting_chat.contact_lookup import ContactResult
from utils.openalex import normalize_openalex_id

DEFAULT_LIST_PEOPLE = 25
MAX_LIST_PEOPLE = 100
MAX_EMAIL_LOOKUPS = 25  # people per find_emails call
# WebSocket event kind for a list change made outside a turn's own tools.
LIST_UPDATED = "list_updated"
KEY_PAPERS = 3  # papers shown per person; every matched one is stored
MAX_REASON_CHARS = 300
_MAX_TITLE_CHARS = 200
_MAX_READ_TITLE_CHARS = 120
_MAX_REMOVED_LISTED = 200
_SHORT_REASON_CHARS = 100
# Well under the 128 KiB tool result cap; past it, read_list sheds papers.
_READ_BYTE_BUDGET = 96 * 1024
_AUTHOR_ID = re.compile(r"^A\d+$")
# A spreadsheet runs a cell starting with these as a formula.
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

CSV_HEADER = [
    "Rank",
    "Name",
    "Institution",
    "Country",
    "Why they fit",
    "ORCID",
    "Email",
    "Email source",
    "OpenAlex URL",
    "h-index",
    "Works",
    "Citations",
    *(
        column
        for number in range(1, KEY_PAPERS + 1)
        for column in (f"Paper {number}", f"Paper {number} link")
    ),
]


def author_id(value: object) -> str:
    """The bare upper-case OpenAlex author id in ``value``, or ``""``."""
    bare = normalize_openalex_id(str(value or "")).upper()
    return bare if _AUTHOR_ID.match(bare) else ""


def openalex_url(openalex_id: str) -> str:
    return f"https://openalex.org/{openalex_id}"


def orcid_url(orcid: str) -> str:
    return f"https://orcid.org/{orcid}" if orcid else ""


def _line(value: object, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def _reason(value: object) -> str | None:
    """A one-line reason, or ``None`` when the model gave none."""
    if not isinstance(value, str):
        return None
    return _line(value, MAX_REASON_CHARS) or None


def _count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _paper(work: dict) -> dict:
    paper = {
        "title": _line(work.get("title"), _MAX_TITLE_CHARS),
        "year": work.get("year") if isinstance(work.get("year"), int) else None,
        "venue": _line(work.get("venue"), _MAX_TITLE_CHARS),
        "url": str(work.get("url") or ""),
        "author_position": str(work.get("author_position") or ""),
    }
    if work.get("corresponding"):
        paper["corresponding"] = True
    return paper


def _candidate_record(person: dict) -> dict:
    """What a list row is filled from, from one ``find_people`` person."""
    return {
        "name": _line(person.get("name"), 255),
        "institution": _line(person.get("institution"), 255),
        "country": _line(person.get("country"), 8),
        "orcid": _line(person.get("orcid"), 32),
        "h_index": _count(person.get("h_index")),
        "works_count": _count(person.get("works_count")),
        "cited_by_count": _count(person.get("cited_by_count")),
        "works": [
            _paper(work)
            for work in person.get("matched_works") or []
            if isinstance(work, dict)
        ],
    }


def _csv_cell(value: object) -> str:
    text = "" if value is None else str(value)
    return f"'{text}" if text.startswith(_FORMULA_PREFIXES) else text


def _size(result: dict) -> int:
    # As the toolset measures a result: ASCII-escaped JSON.
    return len(json.dumps(result).encode("utf-8"))


def _fit_read(result: dict) -> dict:
    """Shrink a ``read_list`` result until it fits the byte budget.

    Papers go first, then reasons are shortened, then the tail of the list is
    left out; each step that loses something says so in ``notes``.
    """
    keep = KEY_PAPERS
    while keep > 0 and _size(result) > _READ_BYTE_BUDGET:
        keep -= 1
        for person in result["people"]:
            person["key_papers"] = person["key_papers"][:keep]
    notes = result.setdefault("notes", [])
    if _size(result) > _READ_BYTE_BUDGET:
        for person in result["people"]:
            person["reason"] = _line(person["reason"], _SHORT_REASON_CHARS)
        notes.append("Reasons are shortened here to fit; the list keeps them whole.")
    shown = len(result["people"])
    while shown > 1 and _size(result) > _READ_BYTE_BUDGET:
        shown -= 1
        result["people"] = result["people"][:shown]
    if shown < result["count"]:
        notes.append(
            f"Only the first {shown} of {result['count']} people fit here; the "
            "rest are still on the list."
        )
    if not notes:
        result.pop("notes")
    return result


class RecruitingListService:
    """Reads and changes recruiting lists; every write takes the list's lock."""

    # -- what find_people found ------------------------------------------

    def record_candidates(
        self, conversation: AgentConversation, people: list[dict]
    ) -> None:
        """Keep the people one ``find_people`` call returned in this chat."""
        records = {}
        for person in people:
            openalex_id = author_id(person.get("openalex_id"))
            if openalex_id:
                records.setdefault(openalex_id, _candidate_record(person))
        if not records:
            return
        RecruitingCandidate.objects.bulk_create(
            [
                RecruitingCandidate(
                    conversation=conversation, openalex_id=openalex_id, record=record
                )
                for openalex_id, record in records.items()
            ],
            update_conflicts=True,
            unique_fields=["conversation", "openalex_id"],
            update_fields=["record", "updated_date"],
        )

    # -- the agent's writes ------------------------------------------------

    def set_list(self, conversation: AgentConversation, people: object) -> dict:
        """Make the list ``people``, best fit first; the tool result.

        Each item is ``{"openalex_id", "reason"}``. A person already on the
        list keeps their reason when ``reason`` is left out; a newcomer needs
        one, and must have been returned by ``find_people`` in this chat.
        People on the list but not in ``people`` are dropped. What is refused
        is reported in ``notes``. When everything given is refused, the list
        is left as it was rather than emptied.
        """
        if not isinstance(people, list):
            return {"error": "people must be a list of {openalex_id, reason}"}
        notes: list[str] = []
        requested = self._requested(people, notes)
        if len(requested) > MAX_LIST_PEOPLE:
            notes.append(
                f"A list holds at most {MAX_LIST_PEOPLE} people; the last "
                f"{len(requested) - MAX_LIST_PEOPLE} were left off."
            )
            requested = requested[:MAX_LIST_PEOPLE]
        with transaction.atomic():
            recruiting_list = self._locked_list(conversation)
            current = {
                entry.openalex_id: entry
                for entry in recruiting_list.entries.order_by("rank", "id")
            }
            removed = self._removed_ids(recruiting_list)
            newcomers = [
                openalex_id
                for openalex_id, _reason in requested
                if openalex_id not in current and openalex_id not in removed
            ]
            candidates = dict(
                RecruitingCandidate.objects.filter(
                    conversation=conversation, openalex_id__in=newcomers
                ).values_list("openalex_id", "record")
            )
            accepted = []
            for openalex_id, reason in requested:
                if openalex_id in removed:
                    notes.append(
                        f"{openalex_id} was removed by the user and stays off the list."
                    )
                elif openalex_id in current:
                    accepted.append((openalex_id, reason))
                elif openalex_id not in candidates:
                    notes.append(
                        f"{openalex_id} was not returned by find_people in this "
                        "chat, so it was left off; find them with find_people "
                        "first."
                    )
                elif reason is None:
                    notes.append(f"{openalex_id} needs a reason to be added.")
                else:
                    accepted.append((openalex_id, reason))
            if people and not accepted:
                notes.append("Nothing given could be listed; the list is unchanged.")
                return self._change_result(
                    recruiting_list, list(current.values()), False, [], [], notes
                )
            entries, added, dropped, changed = self._apply(
                recruiting_list, current, accepted, candidates
            )
            if changed:
                recruiting_list.version += 1
                recruiting_list.save(update_fields=["version", "updated_date"])
        return self._change_result(
            recruiting_list, entries, changed, added, dropped, notes
        )

    @staticmethod
    def _requested(people: list, notes: list[str]) -> list[tuple[str, str | None]]:
        requested = []
        seen = set()
        for item in people:
            if not isinstance(item, dict):
                notes.append("Skipped an item that is not an object.")
                continue
            openalex_id = author_id(item.get("openalex_id"))
            if not openalex_id:
                notes.append(
                    f"Skipped {str(item.get('openalex_id'))[:40]!r}: not an "
                    "OpenAlex author id."
                )
                continue
            if openalex_id in seen:
                notes.append(f"{openalex_id} was given twice; kept the first.")
                continue
            seen.add(openalex_id)
            requested.append((openalex_id, _reason(item.get("reason"))))
        return requested

    def _apply(self, recruiting_list, current, accepted, candidates):
        before = [(entry.openalex_id, entry.reason) for entry in current.values()]
        kept = {openalex_id for openalex_id, _reason in accepted}
        dropped = [openalex_id for openalex_id in current if openalex_id not in kept]
        if dropped:
            # A hard delete: a soft-deleted row would read as a user removal.
            RecruitingListEntry.all_objects.filter(
                recruiting_list=recruiting_list, openalex_id__in=dropped
            ).delete()
        now = timezone.now()
        entries, updated, created, added = [], [], [], []
        for rank, (openalex_id, reason) in enumerate(accepted, start=1):
            entry = current.get(openalex_id)
            if entry is None:
                entry = self._new_entry(
                    recruiting_list, openalex_id, rank, reason, candidates[openalex_id]
                )
                created.append(entry)
                added.append(openalex_id)
            elif entry.rank != rank or (reason is not None and reason != entry.reason):
                entry.rank = rank
                if reason is not None:
                    entry.reason = reason
                entry.updated_date = now
                updated.append(entry)
            entries.append(entry)
        if updated:
            RecruitingListEntry.objects.bulk_update(
                updated, ["rank", "reason", "updated_date"]
            )
        if created:
            RecruitingListEntry.objects.bulk_create(created)
        after = [(entry.openalex_id, entry.reason) for entry in entries]
        return entries, added, dropped, before != after

    @staticmethod
    def _new_entry(recruiting_list, openalex_id, rank, reason, record):
        return RecruitingListEntry(
            recruiting_list=recruiting_list,
            openalex_id=openalex_id,
            rank=rank,
            reason=reason,
            name=record.get("name") or openalex_id,
            institution=record.get("institution") or "",
            country=record.get("country") or "",
            orcid=record.get("orcid") or "",
            h_index=record.get("h_index"),
            works_count=record.get("works_count"),
            cited_by_count=record.get("cited_by_count"),
            works=record.get("works") or [],
        )

    @staticmethod
    def _change_result(recruiting_list, entries, changed, added, dropped, notes):
        result = {
            "version": recruiting_list.version,
            "changed": changed,
            "count": len(entries),
            "added": added,
            "dropped": dropped,
            "list": [
                {
                    "rank": rank,
                    "openalex_id": entry.openalex_id,
                    "name": entry.name,
                }
                for rank, entry in enumerate(entries, start=1)
            ],
        }
        if notes:
            result["notes"] = notes
        if _size(result) > _READ_BYTE_BUDGET:
            # Only extreme names get here; the ids still confirm the order.
            for row in result["list"]:
                row.pop("name")
        return result

    # -- the user's writes -------------------------------------------------

    def remove_person(
        self, conversation: AgentConversation, openalex_id: str
    ) -> dict | None:
        """Take a person off the list for good; ``None`` if not on it."""
        openalex_id = author_id(openalex_id)
        if not openalex_id:
            return None
        with transaction.atomic():
            recruiting_list = (
                RecruitingList.objects.select_for_update()
                .filter(conversation=conversation)
                .first()
            )
            if recruiting_list is None:
                return None
            entry = recruiting_list.entries.filter(openalex_id=openalex_id).first()
            if entry is None:
                return None
            entry.rank = None
            entry.is_removed = True
            entry.is_public = False
            entry.is_removed_date = timezone.now()
            entry.save(
                update_fields=[
                    "rank",
                    "is_removed",
                    "is_public",
                    "is_removed_date",
                    "updated_date",
                ]
            )
            remaining = list(recruiting_list.entries.order_by("rank", "id"))
            for rank, kept in enumerate(remaining, start=1):
                kept.rank = rank
            RecruitingListEntry.objects.bulk_update(remaining, ["rank"])
            recruiting_list.version += 1
            recruiting_list.save(update_fields=["version", "updated_date"])
        return self.summary(conversation)

    # -- email lookups -------------------------------------------------------

    def begin_email_lookups(
        self,
        conversation: AgentConversation,
        openalex_ids: list[str],
        *,
        skip_found: bool = False,
        stale_after: timedelta | None = None,
    ) -> tuple[list[RecruitingListEntry], dict[str, str]]:
        """Mark the listed people among ``openalex_ids`` as being looked up.

        Returns the entries now ``searching`` and, for each id left alone, why:
        ``not_on_list``, ``searching`` (a lookup is already running; one
        started more than ``stale_after`` ago is taken over instead), or
        ``found`` when ``skip_found``. Bumps the version when anything starts.
        """
        wanted = [author_id(value) for value in openalex_ids]
        skipped = {
            str(value): "not_on_list"
            for value, bare in zip(openalex_ids, wanted, strict=True)
            if not bare
        }
        wanted = list(dict.fromkeys(bare for bare in wanted if bare))
        now = timezone.now()
        with transaction.atomic():
            recruiting_list = (
                RecruitingList.objects.select_for_update()
                .filter(conversation=conversation)
                .first()
            )
            entries = (
                {
                    entry.openalex_id: entry
                    for entry in recruiting_list.entries.filter(openalex_id__in=wanted)
                }
                if recruiting_list is not None
                else {}
            )
            started = []
            searching = RecruitingListEntry.EmailStatus.SEARCHING
            for openalex_id in wanted:
                entry = entries.get(openalex_id)
                if entry is None:
                    skipped[openalex_id] = "not_on_list"
                elif (
                    entry.email_status == RecruitingListEntry.EmailStatus.SEARCHING
                    and (
                        stale_after is None
                        or entry.email_checked_at is None
                        or entry.email_checked_at > now - stale_after
                    )
                ):
                    skipped[openalex_id] = "searching"
                elif skip_found and (
                    entry.email_status == RecruitingListEntry.EmailStatus.FOUND
                ):
                    skipped[openalex_id] = "found"
                else:
                    entry.email_status = searching
                    entry.email_checked_at = now
                    entry.updated_date = now
                    started.append(entry)
            if started:
                RecruitingListEntry.objects.bulk_update(
                    started, ["email_status", "email_checked_at", "updated_date"]
                )
                recruiting_list.version += 1
                recruiting_list.save(update_fields=["version", "updated_date"])
        return started, skipped

    def store_email_results(
        self, conversation: AgentConversation, results: dict[str, ContactResult]
    ) -> list[RecruitingListEntry]:
        """Record finished lookups, keyed by OpenAlex id; bumps the version.

        A ``found`` result keeps its address and source; ``not_found`` clears
        them; ``none`` (refused before it ran) keeps an address found earlier.
        People no longer on the list are skipped.
        """
        now = timezone.now()
        with transaction.atomic():
            recruiting_list = (
                RecruitingList.objects.select_for_update()
                .filter(conversation=conversation)
                .first()
            )
            if recruiting_list is None or not results:
                return []
            entries = list(
                recruiting_list.entries.filter(openalex_id__in=list(results))
            )
            for entry in entries:
                result = results[entry.openalex_id]
                if result.status == RecruitingListEntry.EmailStatus.NONE:
                    # Refused before it ran: an address found earlier stays.
                    entry.email_status = (
                        RecruitingListEntry.EmailStatus.FOUND
                        if entry.email
                        else RecruitingListEntry.EmailStatus.NONE
                    )
                else:
                    found = result.status == RecruitingListEntry.EmailStatus.FOUND
                    entry.email_status = result.status
                    entry.email = result.email if found else ""
                    entry.email_source_url = result.source_url if found else ""
                entry.email_checked_at = now
                entry.updated_date = now
            if entries:
                RecruitingListEntry.objects.bulk_update(
                    entries,
                    [
                        "email_status",
                        "email",
                        "email_source_url",
                        "email_checked_at",
                        "updated_date",
                    ],
                )
                recruiting_list.version += 1
                recruiting_list.save(update_fields=["version", "updated_date"])
        return entries

    # -- reads ---------------------------------------------------------------

    def summary(self, conversation: AgentConversation) -> dict:
        """Enough for a client to tell the list changed since it last looked."""
        recruiting_list = self._list(conversation)
        if recruiting_list is None:
            return {"version": 0, "updated_date": None, "count": 0}
        return {
            "version": recruiting_list.version,
            "updated_date": recruiting_list.updated_date,
            "count": recruiting_list.entries.count(),
        }

    def read(self, conversation: AgentConversation) -> dict:
        """The list as the agent reads it, with the ids the user removed."""
        recruiting_list = self._list(conversation)
        if recruiting_list is None:
            return {"version": 0, "count": 0, "people": [], "removed_by_user": []}
        entries = list(recruiting_list.entries.order_by("rank", "id"))
        removed = list(
            RecruitingListEntry.all_objects.filter(
                recruiting_list=recruiting_list, is_removed=True
            )
            .order_by("-is_removed_date", "-id")
            .values_list("openalex_id", "name")
        )
        result = {
            "version": recruiting_list.version,
            "count": len(entries),
            "people": [
                {
                    "rank": entry.rank,
                    "openalex_id": entry.openalex_id,
                    "name": entry.name,
                    "institution": entry.institution,
                    "country": entry.country,
                    "reason": entry.reason,
                    "h_index": entry.h_index,
                    "works_count": entry.works_count,
                    "cited_by_count": entry.cited_by_count,
                    "email": entry.email,
                    "email_status": entry.email_status,
                    "key_papers": [
                        _line(work.get("title"), _MAX_READ_TITLE_CHARS)
                        for work in entry.works[:KEY_PAPERS]
                    ],
                }
                for entry in entries
            ],
            "removed_by_user": [
                {"openalex_id": openalex_id, "name": name}
                for openalex_id, name in removed[:_MAX_REMOVED_LISTED]
            ],
        }
        if len(removed) > _MAX_REMOVED_LISTED:
            result["notes"] = [
                f"{len(removed) - _MAX_REMOVED_LISTED} more people removed by the "
                "user are not listed; the server still refuses them."
            ]
        return _fit_read(result)

    def representation(self, conversation: AgentConversation) -> dict:
        """The list as the API returns it."""
        recruiting_list = self._list(conversation)
        summary = self.summary(conversation)
        if recruiting_list is None:
            return {**summary, "people": [], "removed": []}
        entries = recruiting_list.entries.order_by("rank", "id")
        removed = RecruitingListEntry.all_objects.filter(
            recruiting_list=recruiting_list, is_removed=True
        ).order_by("-is_removed_date", "-id")
        return {
            **summary,
            "people": [self.person(entry) for entry in entries],
            "removed": [
                {
                    "openalex_id": entry.openalex_id,
                    "name": entry.name,
                    "removed_date": entry.is_removed_date,
                }
                for entry in removed
            ],
        }

    @staticmethod
    def person(entry: RecruitingListEntry) -> dict:
        """One person as the API returns them."""
        return {
            "rank": entry.rank,
            "openalex_id": entry.openalex_id,
            "name": entry.name,
            "institution": entry.institution,
            "country": entry.country,
            "reason": entry.reason,
            "orcid": entry.orcid,
            "orcid_url": orcid_url(entry.orcid),
            "openalex_url": openalex_url(entry.openalex_id),
            "email": entry.email,
            "email_source_url": entry.email_source_url,
            "email_status": entry.email_status,
            "h_index": entry.h_index,
            "works_count": entry.works_count,
            "cited_by_count": entry.cited_by_count,
            "key_papers": [
                {
                    "title": work.get("title", ""),
                    "year": work.get("year"),
                    "venue": work.get("venue", ""),
                    "url": work.get("url", ""),
                }
                for work in entry.works[:KEY_PAPERS]
            ],
            "matched_papers_count": len(entry.works),
        }

    def export_csv(self, conversation: AgentConversation) -> str:
        """The list as CSV, best fit first; people the user removed are left out."""
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(CSV_HEADER)
        recruiting_list = self._list(conversation)
        entries = (
            recruiting_list.entries.order_by("rank", "id")
            if recruiting_list is not None
            else []
        )
        for entry in entries:
            papers = []
            for index in range(KEY_PAPERS):
                work = entry.works[index] if index < len(entry.works) else {}
                papers.extend([work.get("title", ""), work.get("url", "")])
            writer.writerow(
                [
                    _csv_cell(value)
                    for value in (
                        entry.rank,
                        entry.name,
                        entry.institution,
                        entry.country,
                        entry.reason,
                        entry.orcid,
                        entry.email,
                        entry.email_source_url,
                        openalex_url(entry.openalex_id),
                        entry.h_index,
                        entry.works_count,
                        entry.cited_by_count,
                        *papers,
                    )
                ]
            )
        return buffer.getvalue()

    # -- helpers -------------------------------------------------------------

    @staticmethod
    def _list(conversation: AgentConversation) -> RecruitingList | None:
        return RecruitingList.objects.filter(conversation=conversation).first()

    @staticmethod
    def _locked_list(conversation: AgentConversation) -> RecruitingList:
        RecruitingList.objects.get_or_create(conversation=conversation)
        return RecruitingList.objects.select_for_update().get(conversation=conversation)

    @staticmethod
    def _removed_ids(recruiting_list: RecruitingList) -> set[str]:
        return set(
            RecruitingListEntry.all_objects.filter(
                recruiting_list=recruiting_list, is_removed=True
            ).values_list("openalex_id", flat=True)
        )
