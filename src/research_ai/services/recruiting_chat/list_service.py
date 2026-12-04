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
  hides whoever now fails (``replace_filters``, ``apply_brief_filters``).
- A hidden person is off the list everywhere but in the agent's
  ``passing_again``, and keeps their place, reason and email (an email lookup
  in flight still stores its result). They come back when the recruiter's
  filter change lets them pass, unless the recruiter typed a message since
  they were hidden: then they may no longer fit, and they stay hidden until
  something judges them. The agent brings anyone who passes back with
  ``set_list``; nothing else deletes or restores them. At most
  ``MAX_LIST_PEOPLE`` are shown: past that, a filter change leaves the lowest
  in the saved order hidden.
- Shown and hidden people share one saved order (``RecruitingListEntry.rank``,
  which may have gaps); the rank shown is the position among the shown.
  ``set_list`` never moves a hidden person: the people it lists take the
  places the hidden ones do not hold.
- The agent cannot revise a list it has not seen: after the recruiter changes
  the filters, ``set_list`` is refused until the turn has read the list
  (``RecruitingList.unread_change_version``), because it would drop or bring
  back people from the agent's older picture of the list. Until then
  ``change_notice`` tells the agent what changed.
- With each revision the agent also leaves its brief and the number of people
  wanted, and ``save_searches`` keeps its searches: what a refill job works
  from after a filter change (``refill_service``, ``refill_list``). They are
  never shown.

Reads that reach the browser take ``limit``: how many people from the top the
viewer may see (``None`` for all; see ``access_service``). Everyone below it
is left out as if not on the list, and counts are of the visible people.

Every change bumps ``RecruitingList.version`` so a client knows to refetch,
including an email lookup starting or finishing (``begin_email_lookups``,
``store_email_results``; the lookup itself is ``contact_service``'s).
"""

import csv
import io
import itertools
import json
import re
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models import Max, QuerySet
from django.utils import timezone

from research_ai.models import (
    AgentConversation,
    AgentConversationMessage,
    RecruitingCandidate,
    RecruitingList,
    RecruitingListEntry,
)
from research_ai.services.recruiting_chat import refill_state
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
from research_ai.services.recruiting_chat.past_institutions import past_institutions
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
MAX_BRIEF_CHARS = 1500
MAX_SAVED_SEARCHES = 3
# More sets of filters than this are never gone through between two messages.
_MAX_REFILLED_RULES = 50
_MAX_TITLE_CHARS = 200
_MAX_READ_TITLE_CHARS = 120
_MAX_REMOVED_LISTED = 200
_SHORT_REASON_CHARS = 100
# What a set_filters result tells of each person who passes again.
_PASSING_AGAIN_KEYS = ("openalex_id", "name", "institution", "country", "reason")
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
    "force: {filters}. People who fail them have been taken off the list, and "
    "people who pass may have been put on it, so the list is not as you last "
    "saw it; call read_list before you revise it or answer about it.{refill}]"
)
REFILL_CUT_SHORT = (
    "A refill of the list under the filters in force was cut short or never "
    "ran: people may be missing from it, and some on it may have no reason yet."
)
REFILL_NOTICE = (
    "[Server note, not from the recruiter: " + REFILL_CUT_SHORT + " Call "
    "read_list before you revise the list or answer about it.]"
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
    "LinkedIn",
    "LinkedIn source",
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


def clean_reason(value: object) -> str | None:
    """A one-line reason, or ``None`` when the model gave none."""
    if not isinstance(value, str):
        return None
    return _line(value, MAX_REASON_CHARS) or None


def people_wanted(recruiting_list: RecruitingList) -> int:
    """How many people the recruiter wants on the list."""
    return recruiting_list.people_wanted or DEFAULT_LIST_PEOPLE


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

    With the filters' values (``person_values``) and the past institutions
    read from the author record ``find_people`` passed along, when it had one.
    """
    return {
        **person_values(person.get("openalex_author")),
        "past_institutions": past_institutions(person.get("openalex_author")),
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


def _trim(result: dict, rows: list, least: int) -> bool:
    """Cut the tail of ``rows``, a list in ``result``, down to ``least`` while
    ``result`` is over the byte budget; whether anything was cut."""
    before = len(rows)
    while len(rows) > least and _size(result) > _READ_BYTE_BUDGET:
        rows.pop()
    return len(rows) < before


def fit_result(result: dict) -> dict:
    """Shrink a tool result with ``people``, ``passing_again`` or both until
    it fits the byte budget.

    Papers go first, then reasons are shortened, then the tail of
    ``passing_again`` and after it that of the list is left out; each step
    that loses something says so in ``notes``.
    """
    people = result.get("people", [])
    again = result.get("passing_again", [])
    keep = KEY_PAPERS
    while keep > 0 and _size(result) > _READ_BYTE_BUDGET:
        keep -= 1
        for person in (*people, *again):
            if "key_papers" in person:
                person["key_papers"] = person["key_papers"][:keep]
    notes = result.setdefault("notes", [])
    if _size(result) > _READ_BYTE_BUDGET:
        for person in (*people, *again):
            person["reason"] = _line(person["reason"], _SHORT_REASON_CHARS)
        notes.append("Reasons are shortened here to fit; the list keeps them whole.")
    if _trim(result, again, 0):
        notes.append("Not everyone in passing_again fits here; some are left out.")
    _trim(result, people, 1)
    shown = len(people)
    if "people" in result and shown < result["count"]:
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


def agent_person(entry: RecruitingListEntry, filters: SearchFilters | None) -> dict:
    """One person as ``read_list`` gives them, listed or hidden."""
    return {
        "openalex_id": entry.openalex_id,
        "name": entry.name,
        **_position(entry, filters),
        "reason": entry.reason,
        "h_index": entry.h_index,
        "works_count": entry.works_count,
        "cited_by_count": entry.cited_by_count,
        "experience_years": experience_years(entry.first_paper_year),
        "key_papers": [
            _line(work.get("title"), _MAX_READ_TITLE_CHARS)
            for work in entry.works[:KEY_PAPERS]
        ],
    }


def record_fields(record: dict) -> dict:
    """A row's fields from a candidate's record, but for the name."""
    return {
        "institution": record.get("institution") or "",
        "country": record.get("country") or "",
        "orcid": record.get("orcid") or "",
        "h_index": record.get("h_index"),
        "works_count": record.get("works_count"),
        "cited_by_count": record.get("cited_by_count"),
        "works": record.get("works") or [],
        "current_institutions": record.get("current_institutions") or [],
        "sector": record.get("sector") or "",
        "first_paper_year": record.get("first_paper_year"),
        "last_paper_year": record.get("last_paper_year"),
        "past_institutions": record.get("past_institutions") or [],
    }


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
        brief: str | None = None,
        wanted: int | None = None,
    ) -> dict:
        """Make the list ``people``, best fit first; the tool result.

        Each item is ``{"openalex_id", "reason"}``. A person already on the
        list, or hidden by a filter change, keeps their reason when ``reason``
        is left out; a newcomer needs one, and must have been returned by
        ``find_people`` in this chat. People on the list but not in ``people``
        are dropped; hidden people left out stay as they are. What is refused
        is reported in ``notes``. When everything given is refused, the list
        is left as it was rather than emptied. Nobody who fails the search's
        filters can be listed.

        ``read_version`` is the version this turn's ``read`` returned, or
        ``None`` when it made none. The call is refused, changing nothing,
        when the recruiter has changed the filters since then.

        ``brief`` (at most ``MAX_BRIEF_CHARS`` are kept) and ``wanted``, how
        many people the recruiter wants, are saved with the revision; left
        out, the ones saved before stand.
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
            recruiting_list = self.locked_list(conversation)
            if self._unread(recruiting_list, read_version):
                return {"error": UNREAD_CHANGE_ERROR}
            current, hidden = {}, {}
            for entry in recruiting_list.entries.order_by("rank", "id"):
                group = hidden if entry.is_hidden else current
                group[entry.openalex_id] = entry
            removed = self.removed_ids(recruiting_list)
            unlisted = [
                openalex_id
                for openalex_id, _reason in requested
                if openalex_id not in current and openalex_id not in removed
            ]
            candidates = dict(
                RecruitingCandidate.objects.filter(
                    conversation=conversation, openalex_id__in=unlisted
                ).values_list("openalex_id", "record")
            )
            check = self._check(recruiting_list)
            known = {**current, **hidden}
            accepted = []
            for openalex_id, reason in requested:
                refusal = self._refuse(
                    openalex_id,
                    reason,
                    failed=self._failing(check, known, candidates, openalex_id),
                    removed=removed,
                    known=known,
                    candidates=candidates,
                )
                if refusal is None:
                    accepted.append((openalex_id, reason))
                else:
                    notes.append(refusal)
            if people and not accepted:
                notes.append("Nothing given could be listed; the list is unchanged.")
                return self._change_result(
                    recruiting_list, list(current.values()), False, [], [], notes
                )
            entries, added, dropped, changed = self._apply(
                recruiting_list, current, hidden, accepted, candidates
            )
            self._save_revised(recruiting_list, changed, brief=brief, wanted=wanted)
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

    def _save_revised(
        self,
        recruiting_list: RecruitingList,
        changed: bool,
        *,
        brief: str | None,
        wanted: int | None,
    ) -> None:
        """Save what a revision by the agent settles: nothing is unread now,
        the list is filled under its filters, and no refill is owed."""
        fields = ["unread_change_version", "refill_owed_attempt"]
        # A revision that changes nothing a client shows leaves ``updated_date``.
        if changed or recruiting_list.unread_change_version is not None:
            fields.append("updated_date")
        recruiting_list.unread_change_version = None
        recruiting_list.refill_owed_attempt = None
        if changed:
            recruiting_list.version += 1
            fields.append("version")
        if brief:
            recruiting_list.brief = brief[:MAX_BRIEF_CHARS]
            recruiting_list.brief_sequence = self._next_sequence(recruiting_list)
            fields.extend(["brief", "brief_sequence"])
        if wanted is not None:
            recruiting_list.people_wanted = max(1, min(wanted, MAX_LIST_PEOPLE))
            fields.append("people_wanted")
        fields.extend(self.mark_refilled(recruiting_list))
        recruiting_list.save(update_fields=fields)

    @staticmethod
    def _refuse(openalex_id, reason, *, failed, removed, known, candidates):
        """Why a person cannot be listed, as a note; ``None`` when they can."""
        if openalex_id in removed:
            return f"{openalex_id} was removed by the user and stays off the list."
        if failed is not None:
            return (
                f"{openalex_id} does not pass the search's filters "
                f"({KEY_NAMES[failed]}), so it was left off."
            )
        if openalex_id in known:
            return None
        if openalex_id not in candidates:
            return (
                f"{openalex_id} was not returned by find_people in this chat, so "
                "it was left off; find them with find_people first."
            )
        if reason is None:
            return f"{openalex_id} needs a reason to be added."
        return None

    @staticmethod
    def _failing(check, known, candidates, openalex_id) -> str | None:
        """The filter a person would fail on the list, or ``None``.

        A hidden person whose row fails but whom a later search found to pass
        gets that search's values.
        """
        if check is None:
            return None
        entry = known.get(openalex_id)
        record = candidates.get(openalex_id)
        failed = None
        if entry is not None:
            failed = check.failing_key(entry_values(entry))
            if failed is None or not entry.is_hidden:
                return failed
        if record is None:
            return failed
        failed = check.failing_key(record)
        if entry is not None and failed is None:
            fields = {"name": record.get("name") or entry.name}
            fields.update(record_fields(record))
            for field, value in fields.items():
                setattr(entry, field, value)
            entry.save(update_fields=[*fields, "updated_date"])
        return failed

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
            requested.append((openalex_id, clean_reason(item.get("reason"))))
        return requested

    def _apply(self, recruiting_list, current, hidden, accepted, candidates):
        before = [(entry.openalex_id, entry.reason) for entry in current.values()]
        kept = {openalex_id for openalex_id, _reason in accepted}
        dropped = [openalex_id for openalex_id in current if openalex_id not in kept]
        if dropped:
            # A hard delete: a soft-deleted row would read as a user removal.
            RecruitingListEntry.all_objects.filter(
                recruiting_list=recruiting_list, openalex_id__in=dropped
            ).delete()
        entries, updated, created = [], [], []
        known = {**current, **hidden}
        # The people left hidden keep their places in the saved order.
        taken = {e.rank for e in hidden.values() if e.openalex_id not in kept}
        places = (rank for rank in itertools.count(1) if rank not in taken)
        for rank, (openalex_id, reason) in zip(places, accepted, strict=False):
            entry = known.get(openalex_id)
            if entry is None:
                entry = self.new_entry(
                    recruiting_list, openalex_id, rank, reason, candidates[openalex_id]
                )
                created.append(entry)
            elif self._place(entry, rank, reason):
                updated.append(entry)
            entries.append(entry)
        if updated:
            RecruitingListEntry.objects.bulk_update(
                updated, ["rank", "reason", "hidden_sequence", "updated_date"]
            )
        if created:
            RecruitingListEntry.objects.bulk_create(created)
        added = [
            entry.openalex_id for entry in entries if entry.openalex_id not in current
        ]
        after = [(entry.openalex_id, entry.reason) for entry in entries]
        return entries, added, dropped, before != after

    @staticmethod
    def _place(entry: RecruitingListEntry, rank: int, reason: str | None) -> bool:
        """Show ``entry`` at ``rank``, with ``reason`` if given; whether that
        changes the row."""
        placed = (rank, entry.reason if reason is None else reason, None)
        if placed == (entry.rank, entry.reason, entry.hidden_sequence):
            return False
        entry.rank, entry.reason, entry.hidden_sequence = placed
        entry.updated_date = timezone.now()
        return True

    @staticmethod
    def new_entry(recruiting_list, openalex_id, rank, reason, record):
        return RecruitingListEntry(
            recruiting_list=recruiting_list,
            openalex_id=openalex_id,
            rank=rank,
            reason=reason,
            name=record.get("name") or openalex_id,
            **record_fields(record),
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

    def save_searches(
        self, conversation: AgentConversation, searches: list[dict]
    ) -> None:
        """Keep the searches the latest searching turn has made so far, in
        place of an earlier turn's."""
        with transaction.atomic():
            recruiting_list = self.locked_list(conversation)
            unique = [
                search
                for index, search in enumerate(searches)
                if search not in searches[:index]
            ]
            recruiting_list.searches = unique[:MAX_SAVED_SEARCHES]
            recruiting_list.save(update_fields=["searches"])

    # -- what a refill works from --------------------------------------------

    def mark_refilled(self, recruiting_list: RecruitingList) -> list[str]:
        """Note that the list is filled under the filters in force, as far as
        what the recruiter typed so far goes; the fields to save. The caller
        holds the list's lock."""
        typed = self.last_typed_sequence(recruiting_list)
        rules = recruiting_list.refilled_rules
        if recruiting_list.refilled_sequence != typed:
            rules = []
        current = SearchFilters.from_stored(recruiting_list.filters).rules()
        if current not in rules:
            rules = [*rules, current][-_MAX_REFILLED_RULES:]
        recruiting_list.refilled_rules = rules
        recruiting_list.refilled_sequence = typed
        return ["refilled_rules", "refilled_sequence"]

    def is_refilled(self, recruiting_list: RecruitingList) -> bool:
        """Whether the list was filled under the filters in force already and
        the recruiter has typed nothing since."""
        current = SearchFilters.from_stored(recruiting_list.filters).rules()
        typed = self.last_typed_sequence(recruiting_list)
        return (
            current in recruiting_list.refilled_rules
            and recruiting_list.refilled_sequence == typed
        )

    def has_enough(self, recruiting_list: RecruitingList) -> bool:
        """Whether the list shows as many people as the recruiter wants."""
        return self.shown(recruiting_list).count() >= people_wanted(recruiting_list)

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
            visible = {
                entry.openalex_id: entry
                for entry in self.shown(recruiting_list)[:limit]
            }
            entry = visible.get(openalex_id)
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
        their value is unchanged. Whoever now fails is hidden, and hidden
        people who pass again are restored, each to their place, unless a
        message was typed since they were hidden. A change is marked as one
        the agent has not seen.

        The result's ``hidden`` and ``restored`` are the ids taken off the
        list and put back, and ``passing_again`` the people who pass and
        stayed hidden.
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
        brief. Whoever now fails is hidden. Nobody is restored: the result's
        ``passing_again`` has the hidden people who pass, for the agent to
        put back with ``set_list``.
        """

        def from_brief(old: SearchFilters, marked: list[str]) -> list[str]:
            return [*marked, *values]

        return self._save_filters(
            conversation, lambda old: old.replace(**values), from_brief
        )

    def record_filter_line(
        self, conversation: AgentConversation, sequence: int
    ) -> None:
        """Note that the recruiter's message ``sequence`` is a line a filter
        change wrote, not one they typed. The caller holds the conversation's
        lock."""
        recruiting_list = self.locked_list(conversation)
        recruiting_list.filter_line_sequences = [
            *recruiting_list.filter_line_sequences,
            sequence,
        ]
        recruiting_list.save(update_fields=["filter_line_sequences"])

    def change_notice(self, conversation: AgentConversation) -> str | None:
        """What the agent must know before a turn: that the recruiter changed
        the filters and the list has not been revised since, and whether a
        refill of it was cut short; ``None`` when neither is so."""
        recruiting_list = self._list(conversation)
        if recruiting_list is None:
            return None
        cut_short = refill_state.is_cut_short(recruiting_list)
        if recruiting_list.unread_change_version is None:
            return REFILL_NOTICE if cut_short else None
        filters = SearchFilters.from_stored(recruiting_list.filters)
        return CHANGE_NOTICE.format(
            filters=describe(filters),
            refill=f" {REFILL_CUT_SHORT}" if cut_short else "",
        )

    def _save_filters(
        self, conversation, build, from_brief, *, outside_turn: bool = False
    ) -> dict:
        with transaction.atomic():
            recruiting_list = self.locked_list(conversation)
            old = SearchFilters.from_stored(recruiting_list.filters)
            new = build(old)
            marked = _from_brief(
                from_brief(old, list(recruiting_list.filters_from_brief or [])), new
            )
            recruiting_list.filters = new.as_dict()
            recruiting_list.filters_from_brief = marked
            hidden, restored = self._hide_and_restore(
                recruiting_list, FilterCheck(new), restore=outside_turn
            )
            # Bumped even when nobody came or went: the filters are part of
            # what a client shows beside the list.
            recruiting_list.version += 1
            if outside_turn and (new != old or hidden or restored):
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
            passing_again = self._passing_again(recruiting_list, new)
        return {
            "filters": new.as_dict(),
            "filters_from_brief": marked,
            "summary": describe(new),
            "hidden": hidden,
            "restored": restored,
            "passing_again": [
                {key: person[key] for key in _PASSING_AGAIN_KEYS}
                for person in passing_again
            ],
            "changed": new != old,
        }

    def _hide_and_restore(
        self, recruiting_list: RecruitingList, check: FilterCheck, *, restore: bool
    ) -> tuple[list[str], list[str]]:
        """Hide whoever is shown and fails ``check``; with ``restore``, also
        bring back the hidden people who pass and need no recheck, as far as
        the list has room. The ids hidden and restored.

        Past ``MAX_LIST_PEOPLE`` the top of the saved order is shown, whether
        or not it was shown before.
        """
        entries = list(recruiting_list.entries.order_by("rank", "id"))
        typed = self.last_typed_sequence(recruiting_list) if restore else None
        shown = {
            entry.openalex_id
            for entry in [
                entry
                for entry in entries
                if check.passes(entry_values(entry))
                and (
                    not entry.is_hidden
                    or (restore and not self.needs_recheck(entry, typed))
                )
            ][:MAX_LIST_PEOPLE]
        }
        sequence = self._next_sequence(recruiting_list)
        hidden, restored, now = [], [], timezone.now()
        for entry in entries:
            if entry.is_hidden == (entry.openalex_id not in shown):
                continue
            (restored if entry.is_hidden else hidden).append(entry)
            entry.hidden_sequence = None if entry.is_hidden else sequence
            entry.updated_date = now
        RecruitingListEntry.objects.bulk_update(
            [*hidden, *restored], ["hidden_sequence", "updated_date"]
        )
        return (
            [entry.openalex_id for entry in hidden],
            [entry.openalex_id for entry in restored],
        )

    @staticmethod
    def _next_sequence(recruiting_list: RecruitingList) -> int:
        """The sequence the chat's next message will get."""
        return (
            AgentConversation.objects.filter(id=recruiting_list.conversation_id)
            .values_list("next_chat_sequence", flat=True)
            .get()
        )

    @staticmethod
    def last_typed_sequence(recruiting_list: RecruitingList) -> int | None:
        """The sequence of the last message the recruiter typed, if any."""
        return (
            AgentConversationMessage.objects.filter(
                conversation_id=recruiting_list.conversation_id,
                role=AgentConversationMessage.Role.USER,
            )
            .exclude(sequence__in=recruiting_list.filter_line_sequences)
            .aggregate(last=Max("sequence"))["last"]
        )

    @staticmethod
    def needs_recheck(entry: RecruitingListEntry, typed: int | None) -> bool:
        """Whether a hidden person may no longer fit: the recruiter typed a
        message (the last at ``typed``) since they were hidden."""
        return typed is not None and typed >= entry.hidden_sequence

    @staticmethod
    def _passing_again(
        recruiting_list: RecruitingList, filters: SearchFilters
    ) -> list[dict]:
        """The hidden people who pass ``filters``, in the saved order, as the
        agent reads them; at most ``MAX_LIST_PEOPLE``."""
        check = FilterCheck(filters)
        hidden = recruiting_list.entries.filter(hidden_sequence__isnull=False)
        passing = [
            entry
            for entry in hidden.order_by("rank", "id")
            if check.passes(entry_values(entry))
        ]
        return [agent_person(entry, filters) for entry in passing[:MAX_LIST_PEOPLE]]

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
                    for entry in self.shown(recruiting_list).filter(
                        openalex_id__in=wanted
                    )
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
        A LinkedIn profile is stored the same way: what a lookup that ran
        found, or nothing, while a refused one keeps the earlier profile.
        Hidden people's results are stored too, without a version bump: the
        list shows nothing of them. People dropped or removed are skipped.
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
                self._store_result(entry, results[entry.openalex_id], now)
            if entries:
                RecruitingListEntry.objects.bulk_update(
                    entries,
                    [
                        "email_status",
                        "email",
                        "email_source_url",
                        "linkedin_url",
                        "linkedin_source_url",
                        "email_checked_at",
                        "updated_date",
                    ],
                )
            if any(not entry.is_hidden for entry in entries):
                recruiting_list.version += 1
                recruiting_list.save(update_fields=["version", "updated_date"])
        return entries

    @staticmethod
    def _store_result(
        entry: RecruitingListEntry, result: ContactResult, now: datetime
    ) -> None:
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
            entry.linkedin_url = result.linkedin_url
            entry.linkedin_source_url = (
                result.linkedin_source_url if result.linkedin_url else ""
            )
        entry.email_checked_at = now
        entry.updated_date = now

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
        count = self.shown(recruiting_list).count()
        return {
            "version": recruiting_list.version,
            "updated_date": recruiting_list.updated_date,
            "count": count if limit is None else min(count, limit),
        }

    def read(self, conversation: AgentConversation) -> dict:
        """The list as the agent reads it, with the ids the user removed and
        the hidden people who pass the filters again (``passing_again``)."""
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
                "passing_again": [],
                "removed_by_user": [],
            }
        entries = list(self.shown(recruiting_list))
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
                    "rank": rank,
                    **agent_person(entry, filters),
                    "email": entry.email,
                    "email_status": entry.email_status,
                    "linkedin_url": entry.linkedin_url,
                }
                for rank, entry in enumerate(entries, start=1)
            ],
            "passing_again": self._passing_again(recruiting_list, filters),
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
        return fit_result(result)

    def representation(
        self,
        conversation: AgentConversation,
        *,
        limit: int | None = None,
        refilling: bool = False,
    ) -> dict:
        """The list as the API returns it, cut to the top ``limit`` people.

        ``full_access`` says nothing was cut; ``more_people`` that the list
        holds people below the cut (a flag only, never how many).
        ``refilling`` says a refill job is at work, so a reason that is
        missing is on its way.
        """
        recruiting_list = self._list(conversation)
        summary = {
            **self.summary(conversation, limit=limit),
            **self.filters_state(conversation),
            "full_access": limit is None,
        }
        if recruiting_list is None:
            return {**summary, "more_people": False, "people": [], "removed": []}
        entries = list(self.shown(recruiting_list)[: _plus_one(limit)])
        more_people = limit is not None and len(entries) > limit
        entries = entries[:limit]
        removed = RecruitingListEntry.all_objects.filter(
            recruiting_list=recruiting_list, is_removed=True
        ).order_by("-is_removed_date", "-id")
        filters = SearchFilters.from_stored(recruiting_list.filters)
        return {
            **summary,
            "more_people": more_people,
            "people": [
                self._person(entry, rank, filters, refilling=refilling)
                for rank, entry in enumerate(entries, start=1)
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

    def person(self, conversation: AgentConversation, openalex_id: str) -> dict | None:
        """One listed person as the API returns them; ``None`` if not shown."""
        recruiting_list = self._list(conversation)
        if recruiting_list is None:
            return None
        bare = author_id(openalex_id)
        filters = SearchFilters.from_stored(recruiting_list.filters)
        for rank, entry in enumerate(self.shown(recruiting_list), start=1):
            if entry.openalex_id == bare:
                job = refill_state.latest_job(recruiting_list)
                return self._person(
                    entry, rank, filters, refilling=refill_state.is_live(job)
                )
        return None

    @staticmethod
    def _person(
        entry: RecruitingListEntry,
        rank: int,
        filters: SearchFilters,
        *,
        refilling: bool,
    ) -> dict:
        """One person as the API returns them; ``filters`` pick the
        institution, country and sector shown (``shown_position``)."""
        return {
            "rank": rank,
            "openalex_id": entry.openalex_id,
            "name": entry.name,
            **_position(entry, filters),
            "reason": entry.reason,
            "reason_pending": refilling and not entry.reason,
            "orcid": entry.orcid,
            "orcid_url": orcid_url(entry.orcid),
            "openalex_url": openalex_url(entry.openalex_id),
            "email": entry.email,
            "email_source_url": entry.email_source_url,
            "email_status": entry.email_status,
            "linkedin_url": entry.linkedin_url,
            "linkedin_source_url": entry.linkedin_source_url,
            "h_index": entry.h_index,
            "works_count": entry.works_count,
            "cited_by_count": entry.cited_by_count,
            "first_paper_year": entry.first_paper_year,
            "experience_years": experience_years(entry.first_paper_year),
            "past_institutions": entry.past_institutions,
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
            self.shown(recruiting_list)[:limit] if recruiting_list is not None else []
        )
        filters = (
            SearchFilters.from_stored(recruiting_list.filters)
            if recruiting_list is not None
            else None
        )
        for rank, entry in enumerate(entries, start=1):
            position = _position(entry, filters)
            papers = []
            for index in range(KEY_PAPERS):
                work = entry.works[index] if index < len(entry.works) else {}
                papers.extend([work.get("title", ""), work.get("url", "")])
            writer.writerow(
                [
                    _csv_cell(value)
                    for value in (
                        rank,
                        entry.name,
                        position["institution"],
                        position["country"],
                        entry.reason,
                        entry.orcid,
                        entry.email,
                        entry.email_source_url,
                        entry.linkedin_url,
                        entry.linkedin_source_url,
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
    def shown(recruiting_list: RecruitingList) -> QuerySet[RecruitingListEntry]:
        """The people on the list, best fit first: neither removed nor hidden."""
        return recruiting_list.entries.filter(hidden_sequence__isnull=True).order_by(
            "rank", "id"
        )

    @staticmethod
    def _check(recruiting_list: RecruitingList | None) -> FilterCheck | None:
        if recruiting_list is None:
            return None
        filters = SearchFilters.from_stored(recruiting_list.filters)
        return None if filters.is_empty else FilterCheck(filters)

    @staticmethod
    def locked_list(conversation: AgentConversation) -> RecruitingList:
        """The chat's list, locked; made first when there is none yet. Making
        one locks the conversation, which the row points at, so that lock is
        taken before anyone can wait for the row."""
        lists = RecruitingList.objects.select_for_update()
        recruiting_list = lists.filter(conversation=conversation).first()
        if recruiting_list is None:
            AgentConversation.objects.select_for_update().get(id=conversation.id)
            RecruitingList.objects.get_or_create(conversation=conversation)
            recruiting_list = lists.get(conversation=conversation)
        return recruiting_list

    @staticmethod
    def removed_ids(recruiting_list: RecruitingList) -> set[str]:
        return set(
            RecruitingListEntry.all_objects.filter(
                recruiting_list=recruiting_list, is_removed=True
            ).values_list("openalex_id", flat=True)
        )
