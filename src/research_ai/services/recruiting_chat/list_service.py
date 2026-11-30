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
- The search's filters (``filters``) hold for everyone: a person who fails
  them is not kept as a candidate and cannot be listed, and changing them
  drops whoever now fails from the list (``replace_filters``,
  ``apply_brief_filters``). Those rows are deleted, not removed by hand, so a
  person can return when a filter is lifted.
- The agent cannot revise a list it has not seen: after the recruiter changes
  the filters, ``set_list`` is refused until the turn has read the list
  (``RecruitingList.unread_change_version``), because it would drop or bring
  back people from the agent's older picture of the list. Until then
  ``change_notice`` tells the agent what changed.

Reads that reach the browser take ``limit``: how many people from the top the
viewer may see (``None`` for all; see ``access_service``). Everyone below it
is left out as if not on the list, and counts are of the visible people.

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
from research_ai.services.recruiting_chat.filters import (
    FILTER_KEYS,
    KEY_NAMES,
    FilterCheck,
    SearchFilters,
    describe,
    experience_years,
    person_values,
    shown_position,
)
from utils.openalex import normalize_openalex_id

if TYPE_CHECKING:
    from research_ai.services.recruiting_chat.contact_lookup import ContactResult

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
UNREAD_CHANGE_ERROR = (
    "The list was not changed: the recruiter changed the filters since you last "
    "revised it. Call read_list, then send the list again."
)
CHANGE_NOTICE = (
    "[Server note, not from the recruiter: the recruiter has changed the filters "
    "beside the list, and the list has not been revised since. Filters now in "
    "force: {filters}. People who fail them have been dropped, so the list is "
    "not as you last saw it; call read_list before you revise it or answer "
    "about it.]"
)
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
    "Sector",
    "First paper year",
    "Years since first paper",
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
    """What a list row is filled from, from one ``find_people`` person.

    With the filters' values (``person_values``) read from the author record
    ``find_people`` passed along, when it had one.
    """
    return {
        **person_values(person.get("openalex_author")),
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


def _position(entry: RecruitingListEntry, filters: SearchFilters | None) -> dict:
    """The institution, country and sector shown for a row (``shown_position``)."""
    return shown_position(
        entry_values(entry),
        filters,
        institution=entry.institution,
        country=entry.country,
    )


def _plus_one(limit: int | None) -> int | None:
    """One past ``limit``, to tell whether anyone is below it."""
    return None if limit is None else limit + 1


def entry_values(entry: RecruitingListEntry) -> dict:
    """A list row's values in ``person_values``' shape."""
    return {
        "current_institutions": entry.current_institutions or [],
        "sector": entry.sector or None,
        "first_paper_year": entry.first_paper_year,
        "last_paper_year": entry.last_paper_year,
    }


def _from_brief(keys: object, filters: SearchFilters) -> list[str]:
    """``keys`` that are filter keys with a value, in filter order."""
    keys = set(keys) if isinstance(keys, list) else set()
    return [key for key in FILTER_KEYS if key in keys and filters.is_set(key)]


class RecruitingListService:
    """Reads and changes recruiting lists; every write takes the list's lock."""

    # -- what find_people found ------------------------------------------

    def record_candidates(
        self, conversation: AgentConversation, people: list[dict]
    ) -> None:
        """Keep the people one ``find_people`` call returned in this chat.

        People who fail the search's filters are not kept.
        """
        check = self.filter_check(conversation)
        records = {}
        for person in people:
            openalex_id = author_id(person.get("openalex_id"))
            if openalex_id:
                record = _candidate_record(person)
                if check is None or check.passes(record):
                    records.setdefault(openalex_id, record)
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

    def set_list(
        self,
        conversation: AgentConversation,
        people: object,
        *,
        read_version: int | None = None,
    ) -> dict:
        """Make the list ``people``, best fit first; the tool result.

        Each item is ``{"openalex_id", "reason"}``. A person already on the
        list keeps their reason when ``reason`` is left out; a newcomer needs
        one, and must have been returned by ``find_people`` in this chat.
        People on the list but not in ``people`` are dropped. What is refused
        is reported in ``notes``. When everything given is refused, the list
        is left as it was rather than emptied. Nobody who fails the search's
        filters can be listed.

        ``read_version`` is the version this turn's ``read`` returned, or
        ``None`` when it made none. The call is refused, changing nothing,
        when the recruiter has changed the filters since then.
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
            if self._unread(recruiting_list, read_version):
                return {"error": UNREAD_CHANGE_ERROR}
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
            check = self._check(recruiting_list)
            accepted = []
            for openalex_id, reason in requested:
                failed = self._failing(check, current, candidates, openalex_id)
                if openalex_id in removed:
                    notes.append(
                        f"{openalex_id} was removed by the user and stays off the list."
                    )
                elif failed is not None:
                    notes.append(
                        f"{openalex_id} does not pass the search's filters "
                        f"({KEY_NAMES[failed]}), so it was left off."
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
            self._save_revised(recruiting_list, changed)
        return self._change_result(
            recruiting_list, entries, changed, added, dropped, notes
        )

    @staticmethod
    def _unread(recruiting_list: RecruitingList, read_version: int | None) -> bool:
        """Whether the recruiter's latest change is newer than ``read_version``."""
        unread = recruiting_list.unread_change_version
        if unread is None:
            return False
        return read_version is None or read_version < unread

    @staticmethod
    def _save_revised(recruiting_list: RecruitingList, changed: bool) -> None:
        """Save what a revision by the agent settles: nothing is unread now."""
        if not changed and recruiting_list.unread_change_version is None:
            return
        recruiting_list.unread_change_version = None
        if changed:
            recruiting_list.version += 1
        recruiting_list.save(
            update_fields=["version", "unread_change_version", "updated_date"]
        )

    @staticmethod
    def _failing(check, current, candidates, openalex_id) -> str | None:
        """The filter a person would fail on the list, or ``None``."""
        if check is None:
            return None
        if openalex_id in current:
            return check.failing_key(entry_values(current[openalex_id]))
        if openalex_id in candidates:
            return check.failing_key(candidates[openalex_id])
        return None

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
            current_institutions=record.get("current_institutions") or [],
            sector=record.get("sector") or "",
            first_paper_year=record.get("first_paper_year"),
            last_paper_year=record.get("last_paper_year"),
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
        self,
        conversation: AgentConversation,
        openalex_id: str,
        *,
        limit: int | None = None,
    ) -> dict | None:
        """Take a person off the list for good; ``None`` if not on it.

        With ``limit``, only the top ``limit`` people can be removed; anyone
        below is ``None`` too. Returns the unlimited summary.
        """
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
            if limit is not None:
                visible = recruiting_list.entries.order_by("rank", "id").values_list(
                    "openalex_id", flat=True
                )[:limit]
                if openalex_id not in set(visible):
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

    # -- filters ---------------------------------------------------------------

    def filters(self, conversation: AgentConversation) -> SearchFilters:
        """The search's filters; none set when it has no list yet."""
        recruiting_list = self._list(conversation)
        if recruiting_list is None:
            return SearchFilters()
        return SearchFilters.from_stored(recruiting_list.filters)

    def filter_check(self, conversation: AgentConversation) -> FilterCheck | None:
        """The search's filters as a check, or ``None`` when none is set."""
        return self._check(self._list(conversation))

    def filters_state(self, conversation: AgentConversation) -> dict:
        """``filters`` and ``filters_from_brief`` as the API returns them."""
        recruiting_list = self._list(conversation)
        filters = (
            SearchFilters.from_stored(recruiting_list.filters)
            if recruiting_list is not None
            else SearchFilters()
        )
        return {
            "filters": filters.as_dict(),
            "filters_from_brief": _from_brief(
                recruiting_list.filters_from_brief if recruiting_list else [],
                filters,
            ),
        }

    def replace_filters(
        self, conversation: AgentConversation, filters: SearchFilters
    ) -> dict:
        """Save the recruiter's ``filters`` in place of the search's old ones.

        Keys the agent set from the brief stay marked as such only while
        their value is unchanged. Whoever now fails is dropped from the list.
        A change is marked as one the agent has not seen.
        """

        def from_brief(old: SearchFilters, marked: list[str]) -> list[str]:
            return [key for key in marked if getattr(old, key) == getattr(filters, key)]

        return self._save_filters(
            conversation, lambda old: filters, from_brief, outside_turn=True
        )

    def apply_brief_filters(
        self, conversation: AgentConversation, values: dict
    ) -> dict:
        """Set the filter keys in ``values`` as the agent read them from the
        recruiter's messages, keeping the other keys; marks them from the
        brief. Whoever now fails is dropped from the list.
        """

        def from_brief(old: SearchFilters, marked: list[str]) -> list[str]:
            return [*marked, *values]

        return self._save_filters(
            conversation, lambda old: old.replace(**values), from_brief
        )

    def change_notice(self, conversation: AgentConversation) -> str | None:
        """What the agent must know before a turn: that the recruiter changed
        the filters and the list has not been revised since, or ``None``."""
        recruiting_list = self._list(conversation)
        if recruiting_list is None or recruiting_list.unread_change_version is None:
            return None
        filters = SearchFilters.from_stored(recruiting_list.filters)
        return CHANGE_NOTICE.format(filters=describe(filters))

    def _save_filters(
        self, conversation, build, from_brief, *, outside_turn: bool = False
    ) -> dict:
        with transaction.atomic():
            recruiting_list = self._locked_list(conversation)
            old = SearchFilters.from_stored(recruiting_list.filters)
            new = build(old)
            marked = _from_brief(
                from_brief(old, list(recruiting_list.filters_from_brief or [])), new
            )
            recruiting_list.filters = new.as_dict()
            recruiting_list.filters_from_brief = marked
            dropped = self._drop_failing(recruiting_list, FilterCheck(new))
            # Bumped even when nobody dropped: the filters are part of what a
            # client shows beside the list.
            recruiting_list.version += 1
            if outside_turn and (new != old or dropped):
                recruiting_list.unread_change_version = recruiting_list.version
            recruiting_list.save(
                update_fields=[
                    "filters",
                    "filters_from_brief",
                    "unread_change_version",
                    "version",
                    "updated_date",
                ]
            )
        return {
            "filters": new.as_dict(),
            "filters_from_brief": marked,
            "summary": describe(new),
            "dropped": dropped,
            "changed": new != old,
        }

    @staticmethod
    def _drop_failing(recruiting_list: RecruitingList, check: FilterCheck) -> list:
        """Delete the rows that fail ``check`` and close up the ranks."""
        entries = list(recruiting_list.entries.order_by("rank", "id"))
        dropped = [e.openalex_id for e in entries if not check.passes(entry_values(e))]
        if not dropped:
            return []
        # A real delete: not removed by hand, so they can come back.
        RecruitingListEntry.all_objects.filter(
            recruiting_list=recruiting_list, openalex_id__in=dropped
        ).delete()
        remaining = [e for e in entries if e.openalex_id not in dropped]
        for rank, entry in enumerate(remaining, start=1):
            entry.rank = rank
        RecruitingListEntry.objects.bulk_update(remaining, ["rank"])
        return dropped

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

    def summary(
        self, conversation: AgentConversation, *, limit: int | None = None
    ) -> dict:
        """Enough for a client to tell the list changed since it last looked.

        ``count`` is of the people the viewer may see (``limit``).
        """
        recruiting_list = self._list(conversation)
        if recruiting_list is None:
            return {"version": 0, "updated_date": None, "count": 0}
        count = recruiting_list.entries.count()
        return {
            "version": recruiting_list.version,
            "updated_date": recruiting_list.updated_date,
            "count": count if limit is None else min(count, limit),
        }

    def read(self, conversation: AgentConversation) -> dict:
        """The list as the agent reads it, with the ids the user removed."""
        recruiting_list = self._list(conversation)
        filters = (
            SearchFilters.from_stored(recruiting_list.filters)
            if recruiting_list is not None
            else SearchFilters()
        )
        filters_view = {
            "filters": filters.as_dict(),
            "filters_summary": describe(filters),
        }
        if recruiting_list is None:
            return {
                "version": 0,
                "count": 0,
                **filters_view,
                "people": [],
                "removed_by_user": [],
            }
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
            **filters_view,
            "people": [
                {
                    "rank": entry.rank,
                    "openalex_id": entry.openalex_id,
                    "name": entry.name,
                    **_position(entry, filters),
                    "reason": entry.reason,
                    "h_index": entry.h_index,
                    "works_count": entry.works_count,
                    "cited_by_count": entry.cited_by_count,
                    "experience_years": experience_years(entry.first_paper_year),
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

    def representation(
        self, conversation: AgentConversation, *, limit: int | None = None
    ) -> dict:
        """The list as the API returns it, cut to the top ``limit`` people.

        ``full_access`` says nothing was cut; ``more_people`` that the list
        holds people below the cut (a flag only, never how many).
        """
        recruiting_list = self._list(conversation)
        summary = {
            **self.summary(conversation, limit=limit),
            **self.filters_state(conversation),
            "full_access": limit is None,
        }
        if recruiting_list is None:
            return {**summary, "more_people": False, "people": [], "removed": []}
        entries = list(
            recruiting_list.entries.order_by("rank", "id")[: _plus_one(limit)]
        )
        more_people = limit is not None and len(entries) > limit
        entries = entries[:limit]
        removed = RecruitingListEntry.all_objects.filter(
            recruiting_list=recruiting_list, is_removed=True
        ).order_by("-is_removed_date", "-id")
        return {
            **summary,
            "more_people": more_people,
            "people": [
                self.person(entry, SearchFilters.from_stored(recruiting_list.filters))
                for entry in entries
            ],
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
    def person(
        entry: RecruitingListEntry, filters: SearchFilters | None = None
    ) -> dict:
        """One person as the API returns them; ``filters`` pick the
        institution, country and sector shown (``shown_position``)."""
        return {
            "rank": entry.rank,
            "openalex_id": entry.openalex_id,
            "name": entry.name,
            **_position(entry, filters),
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
            "first_paper_year": entry.first_paper_year,
            "experience_years": experience_years(entry.first_paper_year),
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

    def export_csv(
        self, conversation: AgentConversation, *, limit: int | None = None
    ) -> str:
        """The list as CSV, best fit first, the top ``limit`` people only;
        people the user removed are left out."""
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(CSV_HEADER)
        recruiting_list = self._list(conversation)
        entries = (
            recruiting_list.entries.order_by("rank", "id")[:limit]
            if recruiting_list is not None
            else []
        )
        filters = (
            SearchFilters.from_stored(recruiting_list.filters)
            if recruiting_list is not None
            else None
        )
        for entry in entries:
            position = _position(entry, filters)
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
                        position["institution"],
                        position["country"],
                        entry.reason,
                        entry.orcid,
                        entry.email,
                        entry.email_source_url,
                        openalex_url(entry.openalex_id),
                        entry.h_index,
                        entry.works_count,
                        entry.cited_by_count,
                        position["sector"],
                        entry.first_paper_year,
                        experience_years(entry.first_paper_year),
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
    def _check(recruiting_list: RecruitingList | None) -> FilterCheck | None:
        if recruiting_list is None:
            return None
        filters = SearchFilters.from_stored(recruiting_list.filters)
        return None if filters.is_empty else FilterCheck(filters)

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
