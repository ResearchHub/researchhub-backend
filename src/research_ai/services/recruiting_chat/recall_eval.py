"""Recall check for Scientist Finder: does a brief find the people it should?

A case is a recruiter's real example: the first message of a search (typed
text and attached files, such as a job description and the CV of the person
who turned out to fit) and the OpenAlex ids of the people a good search would
find. ``RecruitingRecallEval.run`` replays the message as a new recruiting
chat of ``user``, runs its first turn in this process with the real model and
OpenAlex, and reports where each expected person showed up: in which
``find_people`` search and at what rank, and where on the list.

Cases hold CVs and other personal data, so they live outside the repository
(see the ``recruiting_recall_eval`` command). The files are stored as text
only: their ``storage_key`` names no object, so the model reads a file's text
and never its page images, which a PDF in a real chat may also send. The chat
is deleted afterwards, as a user would.
"""

import json
import time
import uuid
from dataclasses import dataclass, field

from django.db.models import Sum

from research_ai.models import (
    AgentConversation,
    AgentExecution,
    AgentExecutionMessage,
    AgentFile,
    LLMUsageEvent,
    RecruitingListEntry,
)
from research_ai.services.agent_files.page_images import RenderedPages
from research_ai.services.notebook_chat import NotebookChatService
from research_ai.services.recruiting_chat.access_service import (
    RecruitingAccessService,
)
from research_ai.services.recruiting_chat.list_service import RecruitingListService
from research_ai.services.recruiting_chat.pass_service import RecruitingPassService
from research_ai.services.recruiting_chat.service import (
    WORKFLOW,
    RecruitingChatService,
)
from research_ai.services.recruiting_chat.workflow import RecruitingWorkflow

FIND_PEOPLE = "find_people"


@dataclass(frozen=True)
class CaseFile:
    filename: str
    content_type: str
    text: str
    page_count: int | None = None


@dataclass(frozen=True)
class RecallCase:
    name: str
    message: str
    files: tuple[CaseFile, ...]
    expected: tuple[str, ...]  # bare upper-case OpenAlex author ids

    @classmethod
    def from_dict(cls, data: dict) -> RecallCase:
        expected = tuple(
            _bare_id(item["openalex_id"] if isinstance(item, dict) else item)
            for item in data["expected"]
        )
        if not expected:
            raise ValueError(f"case {data.get('name')!r} expects nobody")
        return cls(
            name=data["name"],
            message=data.get("message", ""),
            files=tuple(
                CaseFile(
                    filename=item["filename"],
                    content_type=item.get("content_type", "text/plain"),
                    text=item["text"],
                    page_count=item.get("page_count"),
                )
                for item in data.get("files", [])
            ),
            expected=expected,
        )


@dataclass
class Search:
    """One find_people call and the people it returned, best first."""

    arguments: dict
    people: list[str]


@dataclass
class Sighting:
    openalex_id: str
    searches: list[tuple[int, int]] = field(default_factory=list)  # (search, rank)
    list_rank: int | None = None


@dataclass
class RecallResult:
    case: str
    conversation_id: int
    status: str
    error: str
    searches: list[Search]
    list_size: int
    sightings: list[Sighting]
    cost_microusd: int
    seconds: float

    @property
    def found(self) -> int:
        """Expected people some search returned."""
        return sum(1 for sighting in self.sightings if sighting.searches)

    @property
    def listed(self) -> int:
        """Expected people on the list."""
        return sum(1 for sighting in self.sightings if sighting.list_rank)


class _InlineEngine(NotebookChatService):
    """Queues nothing on submit: the eval runs the turn itself."""

    def _schedule_turn(self, execution_id: int) -> None:
        return None


class _NoPageImages:
    """A case file has text only, so it has no page to render."""

    def images(self, file, pages) -> RenderedPages:
        return RenderedPages(images=(), failed=tuple(pages))


class RecruitingRecallEval:
    """Runs recall cases as recruiting chats. ``engine_kwargs`` (a fake
    ``provider`` or ``oa_client``) are passed to the turn engine."""

    def __init__(self, **engine_kwargs):
        lists = RecruitingListService()
        passes = RecruitingPassService()
        access = RecruitingAccessService(pass_service=passes)
        workflow = RecruitingWorkflow(
            list_service=lists, pass_service=passes, access_service=access
        )
        self.service = RecruitingChatService(
            engine=_InlineEngine(
                workflow=WORKFLOW,
                workflows={WORKFLOW: workflow},
                **{"page_image_service": _NoPageImages(), **engine_kwargs},
            ),
            list_service=lists,
            pass_service=passes,
            access_service=access,
        )

    def run(self, case: RecallCase, user, model_ref: str | None = None) -> RecallResult:
        started = time.monotonic()
        conversation = self.service.create_conversation(
            user, title=f"Recall eval: {case.name}"[:255]
        )
        try:
            files = [self._upload(user, item) for item in case.files]
            execution = self.service.submit_message(
                conversation,
                case.message,
                model_ref=model_ref,
                file_ids=[item.id for item in files],
            )
            self.service.run_turn(execution.id)
            execution.refresh_from_db()
            return self._result(case, conversation, execution, started)
        finally:
            self.service.delete_conversation(conversation)

    @staticmethod
    def _upload(user, item: CaseFile) -> AgentFile:
        return AgentFile.objects.create(
            user=user,
            filename=item.filename,
            content_type=item.content_type,
            size_bytes=len(item.text.encode()),
            storage_key=f"recall-eval/{uuid.uuid4()}",
            status=AgentFile.Status.READY,
            text=item.text,
            page_count=item.page_count,
            pages_without_text=0 if item.page_count else None,
        )

    def _result(
        self,
        case: RecallCase,
        conversation: AgentConversation,
        execution: AgentExecution,
        started: float,
    ) -> RecallResult:
        searches = _searches(execution)
        listed = [
            entry.openalex_id
            for entry in RecruitingListEntry.objects.filter(
                recruiting_list__conversation=conversation,
                hidden_sequence__isnull=True,
                rank__isnull=False,
            ).order_by("rank")
        ]
        sightings = []
        for openalex_id in case.expected:
            sighting = Sighting(openalex_id)
            for number, search in enumerate(searches, start=1):
                if openalex_id in search.people:
                    rank = search.people.index(openalex_id) + 1
                    sighting.searches.append((number, rank))
            if openalex_id in listed:
                sighting.list_rank = listed.index(openalex_id) + 1
            sightings.append(sighting)
        cost = (
            LLMUsageEvent.objects.filter(execution=execution).aggregate(
                total=Sum("cost_microusd")
            )["total"]
            or 0
        )
        return RecallResult(
            case=case.name,
            conversation_id=conversation.id,
            status=execution.status,
            error=execution.error_message,
            searches=searches,
            list_size=len(listed),
            sightings=sightings,
            cost_microusd=cost,
            seconds=time.monotonic() - started,
        )


def _searches(execution: AgentExecution) -> list[Search]:
    """The turn's find_people calls, in order, with the people each returned."""
    calls: dict[str, dict] = {}
    searches: list[Search] = []
    for message in AgentExecutionMessage.objects.filter(execution=execution).order_by(
        "execution_sequence"
    ):
        for block in message.content or []:
            if block.get("type") == "tool_use" and block.get("name") == FIND_PEOPLE:
                calls[block["id"]] = block.get("input") or {}
            elif block.get("type") == "tool_result" and block["tool_use_id"] in calls:
                searches.append(
                    Search(
                        arguments=calls[block["tool_use_id"]],
                        people=_people(block.get("content")),
                    )
                )
    return searches


def _people(content) -> list[str]:
    """OpenAlex ids in a find_people result, best first; none on an error.

    The result is stored as the tool returned it, a dict; a string is parsed.
    """
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            return []
    if not isinstance(content, dict):
        return []
    return [
        _bare_id(person["openalex_id"])
        for person in content.get("people") or []
        if person.get("openalex_id")
    ]


def _bare_id(value: str) -> str:
    return str(value).rstrip("/").rsplit("/", 1)[-1].upper()
