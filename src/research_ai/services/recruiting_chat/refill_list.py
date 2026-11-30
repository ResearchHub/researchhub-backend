"""What a refill job reads from a recruiting list and writes to it.

Every write takes the list's lock and, under it, checks that the job is still
at work (``is_at_work``): a job that was cancelled, ran out of time, or whose
filters are no longer in force writes nothing, however far it had got. A write
then returns ``None``.

The list's lock comes after the conversation's (see ``refill_service``). An
insert of a row that points at the conversation locks it too, at the latest at
commit, so the one write that makes such rows (``record_candidates``) takes the
conversation's lock before the list's.

The model's word counts for two things only, an order and a reason. ``place``
checks every id against the people the job offered, the filters and the hand
removals, and never drops or moves anyone who is on the list: a newcomer goes
in between, if that puts them within the number of people wanted.
"""

from collections import defaultdict
from dataclasses import dataclass, field

from django.db import transaction
from django.utils import timezone

from research_ai.models import (
    AgentConversation,
    AgentConversationMessage,
    RecruitingCandidate,
    RecruitingList,
    RecruitingListEntry,
    RecruitingRefillJob,
)
from research_ai.services.recruiting_chat import refill_state
from research_ai.services.recruiting_chat.filters import (
    FilterCheck,
    SearchFilters,
    describe,
    experience_years,
)
from research_ai.services.recruiting_chat.list_service import (
    KEY_PAPERS,
    MAX_LIST_PEOPLE,
    RecruitingListService,
    agent_person,
    author_id,
    clean_reason,
    entry_values,
    people_wanted,
    record_fields,
)

# People from the searches that a job puts to the model.
MAX_CANDIDATES = 100
_MAX_MESSAGES = 20
_MAX_MESSAGE_CHARS = 4000
_MAX_TITLE_CHARS = 120
_REASON_PAPERS = 5


@dataclass(frozen=True)
class Material:
    """What the model chooses from, as it reads it.

    ``listed`` is the list in order; ``candidates`` the people the searches
    found, best match first; ``rechecks`` the hidden people who pass the
    filters and were hidden before the recruiter's latest message.
    """

    brief: str
    messages: list[str]
    filters: str
    wanted: int
    listed: list[dict]
    candidates: list[dict]
    rechecks: list[dict]

    @property
    def offered(self) -> list[str]:
        """The ids of everyone who may be picked."""
        return [p["openalex_id"] for p in (*self.rechecks, *self.candidates)]


@dataclass(frozen=True)
class Pick:
    """One person the model picked, to go right below the ``below``-th person
    of ``Material.listed`` (0: above them all)."""

    openalex_id: str
    below: int


@dataclass
class _Placing:
    """One ``place`` call's view of the list."""

    shown: list[RecruitingListEntry]
    hidden: dict[str, RecruitingListEntry]
    removed: set[str]
    records: dict[str, dict]
    check: FilterCheck
    listed: list[str]
    offered: set[str]
    # Newcomers by the listed person they follow; ``None`` for the top.
    after: dict = field(default_factory=lambda: defaultdict(list))


def _papers(works: list, limit: int) -> list[str]:
    papers = []
    for work in works[:limit]:
        title = " ".join(str(work.get("title") or "").split())[:_MAX_TITLE_CHARS]
        details = [str(work[key]) for key in ("year", "author_position") if work[key]]
        papers.append(f"{title} ({', '.join(details)})" if details else title)
    return papers


def _work_view(work: object) -> dict:
    work = work if isinstance(work, dict) else {}
    return {key: work.get(key) for key in ("title", "year", "author_position")}


def _candidate_view(openalex_id: str, record: dict) -> dict:
    works = [_work_view(work) for work in record.get("works") or []]
    return {
        "openalex_id": openalex_id,
        "name": record.get("name"),
        "institution": record.get("institution"),
        "country": record.get("country"),
        "sector": record.get("sector"),
        "h_index": record.get("h_index"),
        "works_count": record.get("works_count"),
        "experience_years": experience_years(record.get("first_paper_year")),
        "matched_papers": len(works),
        "key_papers": _papers(works, KEY_PAPERS),
    }


def _listed_view(
    number: int, entry: RecruitingListEntry, filters: SearchFilters
) -> dict:
    person = agent_person(entry, filters)
    return {
        "number": number,
        "openalex_id": entry.openalex_id,
        "name": entry.name,
        "institution": person["institution"],
        # Papers only where there is no reason to say why they fit.
        **(
            {"reason": entry.reason}
            if entry.reason
            else {"key_papers": person["key_papers"]}
        ),
    }


class RefillListService:
    """A job's side of the list; ``list_service`` holds the list's own rules."""

    def __init__(self, *, list_service: RecruitingListService | None = None):
        self.lists = RecruitingListService() if list_service is None else list_service

    # -- reads -----------------------------------------------------------------

    def is_at_work(self, job_id: int) -> bool:
        """Whether the job may still go on; checked before each model call."""
        job = (
            RecruitingRefillJob.objects.select_related("recruiting_list")
            .filter(id=job_id)
            .first()
        )
        return job is not None and refill_state.is_at_work(job.recruiting_list, job)

    def material(
        self, job: RecruitingRefillJob, candidate_ids: list[str]
    ) -> Material | None:
        """What the model chooses from, or ``None`` when the job is over."""
        with transaction.atomic():
            recruiting_list = self._locked(job.id)
            if recruiting_list is None:
                return None
            filters = SearchFilters.from_stored(recruiting_list.filters)
            check = FilterCheck(filters)
            entries = list(recruiting_list.entries.order_by("rank", "id"))
            shown = [entry for entry in entries if not entry.is_hidden]
            typed = self.lists.last_typed_sequence(recruiting_list)
            rechecks = [
                entry
                for entry in entries
                if entry.is_hidden
                and self.lists.needs_recheck(entry, typed)
                and check.passes(entry_values(entry))
            ]
            known = {entry.openalex_id for entry in (*shown, *rechecks)}
            known |= self.lists.removed_ids(recruiting_list)
            offered = [i for i in candidate_ids if i not in known]
            records = self._records(recruiting_list, offered)
            return Material(
                brief=recruiting_list.brief,
                messages=self._messages_since_brief(recruiting_list),
                filters=describe(filters),
                wanted=people_wanted(recruiting_list),
                listed=[
                    _listed_view(number, entry, filters)
                    for number, entry in enumerate(shown, start=1)
                ],
                candidates=[
                    _candidate_view(openalex_id, records[openalex_id])
                    for openalex_id in offered
                    if openalex_id in records
                ],
                rechecks=[agent_person(entry, filters) for entry in rechecks],
            )

    def known_ids(self, job: RecruitingRefillJob) -> set[str]:
        """The ids of the people on the list and of those removed by hand."""
        recruiting_list = job.recruiting_list
        shown = self.lists.shown(recruiting_list).values_list("openalex_id", flat=True)
        return {*shown, *self.lists.removed_ids(recruiting_list)}

    def without_reason(self, job: RecruitingRefillJob) -> list[dict]:
        """The people on the list who have no reason yet, best fit first, with
        the papers one is written from."""
        filters = SearchFilters.from_stored(job.filters)
        people = []
        for entry in self.lists.shown(job.recruiting_list).filter(reason=""):
            person = agent_person(entry, filters)
            person.pop("reason")
            works = [_work_view(work) for work in entry.works]
            person["key_papers"] = _papers(works, _REASON_PAPERS)
            people.append(person)
        return people

    # -- writes ------------------------------------------------------------------

    def record_candidates(
        self, job: RecruitingRefillJob, people: list[dict]
    ) -> list[str] | None:
        """Keep the people the searches found; their ids, or ``None`` when the
        job is over."""
        with transaction.atomic():
            # Candidate rows point at the conversation.
            AgentConversation.objects.select_for_update().get(
                id=job.recruiting_list.conversation_id
            )
            recruiting_list = self._locked(job.id)
            if recruiting_list is None:
                return None
            self.lists.record_candidates(recruiting_list.conversation, people)
        return [author_id(person.get("openalex_id")) for person in people]

    def place(
        self, job: RecruitingRefillJob, material: Material, picks: list[Pick]
    ) -> list[str] | None:
        """Put the people picked on the list, as far as the rules let them;
        the ids of those added, or ``None`` when the job is over."""
        with transaction.atomic():
            recruiting_list = self._locked(job.id)
            if recruiting_list is None:
                return None
            entries = list(recruiting_list.entries.order_by("rank", "id"))
            placing = _Placing(
                shown=[entry for entry in entries if not entry.is_hidden],
                hidden={e.openalex_id: e for e in entries if e.is_hidden},
                removed=self.lists.removed_ids(recruiting_list),
                records=self._records(
                    recruiting_list, [pick.openalex_id for pick in picks]
                ),
                check=FilterCheck(SearchFilters.from_stored(recruiting_list.filters)),
                listed=[person["openalex_id"] for person in material.listed],
                offered=set(material.offered),
            )
            self._gather(recruiting_list, placing, picks)
            added = self._within_wanted(placing, people_wanted(recruiting_list))
            if added:
                self._save_order(entries, placing, added)
                self._save_change(recruiting_list)
        return [entry.openalex_id for entry in added]

    def write_reasons(
        self, job: RecruitingRefillJob, reasons: dict[str, object]
    ) -> list[str] | None:
        """Save reasons for people on the list who have none; the ids written,
        or ``None`` when the job is over."""
        with transaction.atomic():
            recruiting_list = self._locked(job.id)
            if recruiting_list is None:
                return None
            written, now = [], timezone.now()
            waiting = self.lists.shown(recruiting_list).filter(
                reason="", openalex_id__in=list(reasons)
            )
            for entry in waiting:
                reason = clean_reason(reasons[entry.openalex_id])
                if reason:
                    entry.reason, entry.updated_date = reason, now
                    written.append(entry)
            if written:
                RecruitingListEntry.objects.bulk_update(
                    written, ["reason", "updated_date"]
                )
                self._save_change(recruiting_list)
        return [entry.openalex_id for entry in written]

    # -- placing -----------------------------------------------------------------

    def _gather(
        self, recruiting_list: RecruitingList, placing: _Placing, picks: list[Pick]
    ) -> None:
        """Sort the picks that may be listed by the listed person they follow."""
        seen = {entry.openalex_id for entry in placing.shown}
        for pick in picks:
            if pick.openalex_id in seen:
                continue
            seen.add(pick.openalex_id)
            entry = self._newcomer(recruiting_list, placing, pick.openalex_id)
            if entry is not None:
                placing.after[self._anchor(placing, pick.below)].append(entry)

    def _newcomer(
        self, recruiting_list: RecruitingList, placing: _Placing, openalex_id: str
    ) -> RecruitingListEntry | None:
        """The row of a person picked, or ``None`` when they may not be listed."""
        if openalex_id not in placing.offered or openalex_id in placing.removed:
            return None
        entry = placing.hidden.get(openalex_id)
        record = placing.records.get(openalex_id)
        if entry is not None and placing.check.passes(entry_values(entry)):
            return entry
        if record is None or not placing.check.passes(record):
            return None
        if entry is None:
            return self.lists.new_entry(recruiting_list, openalex_id, None, "", record)
        # The row's own values fail or are missing; this search's pass.
        for name, value in record_fields(record).items():
            setattr(entry, name, value)
        entry.name = record.get("name") or entry.name
        return entry

    @staticmethod
    def _anchor(placing: _Placing, below: int) -> str | None:
        """The person a pick follows: the ``below``-th the model was shown or,
        if they have since left the list, the nearest one before them."""
        shown = {entry.openalex_id for entry in placing.shown}
        for openalex_id in reversed(placing.listed[: max(0, below)]):
            if openalex_id in shown:
                return openalex_id
        return None

    @staticmethod
    def _within_wanted(placing: _Placing, wanted: int) -> list[RecruitingListEntry]:
        """The newcomers whose place on the list is within the number wanted,
        as many as the list has room for; the others leave ``placing.after``."""
        room = MAX_LIST_PEOPLE - len(placing.shown)
        position, added = 0, []
        for anchor in (None, *(entry.openalex_id for entry in placing.shown)):
            if anchor is not None:
                position += 1
            newcomers = placing.after.pop(anchor, [])
            fitting = newcomers[: max(0, min(wanted - position, room - len(added)))]
            position += len(fitting)
            added.extend(fitting)
            placing.after[anchor] = fitting
        return added

    @staticmethod
    def _save_order(
        entries: list[RecruitingListEntry],
        placing: _Placing,
        added: list[RecruitingListEntry],
    ) -> None:
        """Renumber the saved order, shown and hidden together, with the
        newcomers in their places."""
        moving = {entry.openalex_id for entry in added}
        order = list(placing.after[None])
        for entry in entries:
            if entry.openalex_id in moving:
                continue
            # Nobody follows a hidden person.
            order.extend([entry, *placing.after[entry.openalex_id]])
        now, moved, returned, created = timezone.now(), [], [], []
        for rank, entry in enumerate(order, start=1):
            if entry.openalex_id in moving:
                entry.hidden_sequence = None
                (created if entry.pk is None else returned).append(entry)
            elif entry.rank != rank:
                moved.append(entry)
            entry.rank, entry.updated_date = rank, now
        RecruitingListEntry.objects.bulk_update(moved, ["rank", "updated_date"])
        RecruitingListEntry.objects.bulk_update(
            returned,
            ["rank", "hidden_sequence", "name", *record_fields({}), "updated_date"],
        )
        RecruitingListEntry.objects.bulk_create(created)

    # -- helpers -----------------------------------------------------------------

    def _locked(self, job_id: int) -> RecruitingList | None:
        """The job's list, locked, or ``None`` when the job is over. Whoever
        ends a job holds the same lock, so none ends before the caller's
        transaction does."""
        # ``of``: ending a job locks the list first and then the job.
        recruiting_list = RecruitingList.objects.select_for_update(of=("self",)).get(
            refill_jobs__id=job_id
        )
        job = RecruitingRefillJob.objects.get(id=job_id)
        at_work = refill_state.is_at_work(recruiting_list, job)
        return recruiting_list if at_work else None

    @staticmethod
    def _save_change(recruiting_list: RecruitingList) -> None:
        """Save a change to the list as one the agent has not seen."""
        recruiting_list.version += 1
        recruiting_list.unread_change_version = recruiting_list.version
        recruiting_list.save(
            update_fields=["version", "unread_change_version", "updated_date"]
        )

    @staticmethod
    def _records(recruiting_list: RecruitingList, ids: list[str]) -> dict[str, dict]:
        return dict(
            RecruitingCandidate.objects.filter(
                conversation_id=recruiting_list.conversation_id, openalex_id__in=ids
            ).values_list("openalex_id", "record")
        )

    @staticmethod
    def _messages_since_brief(recruiting_list: RecruitingList) -> list[str]:
        """What the recruiter typed after the brief was saved, oldest first,
        without the messages the screen kept from the model."""
        messages = (
            AgentConversationMessage.objects.filter(
                conversation_id=recruiting_list.conversation_id,
                role=AgentConversationMessage.Role.USER,
                sequence__gte=recruiting_list.brief_sequence or 0,
            )
            .exclude(sequence__in=recruiting_list.filter_line_sequences)
            .exclude(content="")
            .exclude(screening__flagged=True)
            .order_by("-sequence")
            .values_list("content", flat=True)[:_MAX_MESSAGES]
        )
        return [content[:_MAX_MESSAGE_CHARS] for content in reversed(messages)]
