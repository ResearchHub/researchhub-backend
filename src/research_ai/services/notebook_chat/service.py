"""The notebook chat assistant: research + note edits driven by user feedback.

A user can keep any number of chats on a note, workflow ``notebook_chat``.
Each chat is its own ``AgentConversation`` -- resolved by id, never by
position -- with its own context lineage and its own busy check. Budget admission
limits the user's total in-flight jobs across chats and proposal drafts. A turn
is split across two processes:

- ``submit_message`` (request path) resolves the conversation, appends the
  user's message, and creates a ``PENDING`` execution via
  ``AgentChatService.prepare_turn`` -- so the chat shows the question
  immediately and the conversation is locked against concurrent turns -- then
  schedules the Celery task on commit. An execution the broker refuses to
  queue is failed on the spot rather than left holding the busy check.
- ``run_turn`` (worker path) atomically claims the execution (``PENDING`` ->
  ``RUNNING``), so a redelivered or duplicated task is a no-op, then rebuilds
  everything durable from the execution row (recorder, context lineage, the
  recorded model and generation config, system prompt, trigger message),
  composes the note + research toolset with
  the conversation owner's permissions, and drives
  ``Agent.continue_conversation``. The recorder persists the trace, marks the
  terminal status, and publishes the assistant's reply to the chat. A
  heartbeat thread renews the turn's budget lease for as long as the worker
  is alive; ``reclaim_lost_turns`` fails a turn whose heartbeat stopped.

The agent acts strictly as the conversation's user and only on the
conversation's note: ``NoteToolset`` enforces note view/edit permissions per
call, so a viewer can chat and research but the edit tool refuses to write for
them, and it is scoped to the routed note, so the model cannot be talked into
touching another note the same user could access.

The same engine serves the note-less research assistant (workflow
``assistant_chat``, see ``services.assistant_chat``): a conversation created
without a note runs with ``create_note`` in its toolset, and every note that
tool creates is attached to the conversation, so later turns can read and edit
exactly those notes and nothing else.

Other chat workflows (``services.recruiting_chat``) run on this engine with
their own toolset, system prompt and message screen, supplied by a
``ChatWorkflow`` the engine looks up by the conversation's workflow (see
``workflows``).

Files the user uploads (``services.agent_files``) are attached to the message
they are sent with. The turn's prompt lists them and carries the short ones in
full, and the attachment tools read or search them for the rest of the
conversation. A model that takes images is also sent a short PDF's pages and
any uploaded image with the message, and can look at any PDF's pages through a
tool.
"""

import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from datetime import timedelta

from django.db import transaction
from django.db.models import Exists, OuterRef, Subquery
from django.db.models.functions import Left
from django.utils import timezone

from note.related_models.note_model import Note
from note.services.note_creation_service import NoteCreationService
from research_ai.models import (
    AgentConversation,
    AgentConversationMessage,
    AgentExecution,
    OpenAlexCardDecision,
)
from research_ai.models.agent import AgentExecutionMessage
from research_ai.prompts.assistant_chat_prompts import (
    build_assistant_chat_system_prompt,
    build_created_notes_notice,
    build_profile_notice,
)
from research_ai.prompts.notebook_chat_prompts import build_notebook_chat_system_prompt
from research_ai.services.agent import (
    AgentRunError,
    AgentService,
    ImageBlock,
    generator_model_ref,
    resolve_provider,
    split_model_ref,
    validate_model_ref,
)
from research_ai.services.agent.model_capabilities import (
    model_capabilities,
    validate_generation_options,
)
from research_ai.services.agent.providers.registry import default_effort
from research_ai.services.agent_files import AgentFileService, Attachment
from research_ai.services.agent_files.delivery import PageImages
from research_ai.services.agent_files.image_loader import PrivateStorageImageLoader
from research_ai.services.agent_files.page_images import (
    PageImageService,
    page_image_count,
)
from research_ai.services.agent_persistence import (
    AgentChatService,
    AgentContextService,
    AgentConversationBusyError,
    AgentConversationService,
    AgentExecutionCancelService,
    AgentExecutionLivenessService,
    NoteAgentConversationService,
)
from research_ai.services.agent_persistence.activity import (
    conversation_activity_events,
)
from research_ai.services.citation_tools import CitationToolset
from research_ai.services.message_screening import (
    MessageRejectedError,
    MessageScreeningService,
)
from research_ai.services.note_tools import NoteToolset
from research_ai.services.notebook_chat.activity import (
    PHASE_RESPONDING,
    PHASE_THINKING,
    PHASE_USING_TOOL,
    drafting_label,
    execution_phase,
    public_activity,
)
from research_ai.services.notebook_chat.attachment_tools import (
    AttachmentToolset,
    attachment_preamble,
    attachment_usage,
)
from research_ai.services.notebook_chat.config import NotebookChatConfig
from research_ai.services.notebook_chat.cover_image_tools import CoverImageToolset
from research_ai.services.notebook_chat.events import (
    TURN_CANCELLED,
    TURN_FAILED,
    TURN_QUEUED,
    ConversationEventPublisher,
    PublishingRecorder,
)
from research_ai.services.notebook_chat.grant_tools import (
    GrantSearchToolset,
    SelectedRFPToolset,
)
from research_ai.services.notebook_chat.people_search_tools import (
    PeopleSearchToolset,
)
from research_ai.services.notebook_chat.proposal_details_tools import (
    ProposalDetailsToolset,
)
from research_ai.services.notebook_chat.researcher_profile_tools import (
    ResearcherProfileToolset,
)
from research_ai.services.notebook_chat.rfp_details_tools import RFPDetailsToolset
from research_ai.services.notebook_chat.streaming import ExecutionStreamStore
from research_ai.services.notebook_chat.toolset import (
    NotebookWebSearchToolset,
    compose_notebook_toolset,
)
from research_ai.services.notebook_chat.web_fetch_tools import WebFetchToolset
from research_ai.services.notebook_chat.workflows import (
    ChatWorkflow,
    WorkflowTurn,
    default_chat_workflow,
)
from research_ai.services.researcher_profile.openalex_tools import OpenAlexToolset
from research_ai.services.usage_budget import (
    AgentLoopBudgetRecorder,
    ReservationHeartbeat,
    atomic_turn_admission,
    effective_generation_options,
    resolve_ai_tier,
    resolve_default_model,
)
from research_ai.services.usage_budget.reservation import claim_deadline
from research_ai.services.user_profile_tools import UserProfileToolset
from research_ai.services.web_fetch import WebFetchService
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
)
from user.models import ResearcherProfile
from utils.openalex import OpenAlex

logger = logging.getLogger(__name__)

WORKFLOW = "notebook_chat"
ASSISTANT_WORKFLOW = "assistant_chat"

# Activity projection scopes for ``NotebookChatService.representation``.
ACTIVITY_ALL = "all"
ACTIVITY_LIVE = "live"

# How long a turn stays in the live projection after its last transition. A
# turn can settle and be displaced as newest by a fresh message between two
# polls -- cancel, then rephrase -- and the settled feed must still reach a
# client whose cached copy shows the turn mid-flight. A stuck answer that
# finally publishes restarts the clock the same way: publication stamps the
# turn's heartbeat, so the re-rendered feed reaches every client regardless of
# which request landed it. The window needs only to outlast a polling
# interval; a client that stopped polling for longer is expected to refetch the
# full projection anyway. It also keeps a just-cancelled turn in scope while
# its worker unwinds, when trace rows can genuinely still land.
ACTIVITY_SETTLED_GRACE = timedelta(seconds=60)

# Derived chat titles are list labels, not documents: one collapsed line,
# well under the model field's 255-char bound.
TITLE_MAX_CHARS = 120

# How much of a chat's newest message the listing carries as a preview,
# truncated in the database so a 20k-character turn never rides along.
LIST_PREVIEW_CHARS = 160


def _derive_title(text: str) -> str:
    """A list-friendly chat name from the first message: one bounded line."""
    return " ".join(text.split())[:TITLE_MAX_CHARS].rstrip()


def _takes_images(model_ref: str) -> bool:
    """Whether the model a turn runs on accepts images.

    Falls back as ``resolve_provider`` does, so the adapter built from the same
    ref judges its model the same way.
    """
    provider_name, model_id = split_model_ref(model_ref or generator_model_ref())
    return model_capabilities(provider_name, model_id or "").vision


def _pages_on_request(attachment: Attachment) -> Attachment:
    """``attachment``, its pages on request where the plan found no room."""
    if attachment.delivery.page_images != PageImages.NO_ROOM:
        return attachment
    delivery = replace(attachment.delivery, page_images=PageImages.ON_REQUEST)
    return replace(attachment, delivery=delivery)


def _stream_phase(stream: dict | None) -> dict | None:
    """Return the live phase implied by the newest transient stream item."""
    if not stream or not stream.get("items"):
        return None

    last_item = stream["items"][-1]
    item_type = last_item.get("type")
    if item_type == "narration":
        return {
            "state": PHASE_RESPONDING,
            "label": "Writing a response",
        }
    if item_type == "thinking":
        return {
            "state": PHASE_THINKING,
            "label": "Thinking",
        }
    if item_type == "tool_draft":
        tool = last_item.get("tool") or ""
        return {
            "state": PHASE_USING_TOOL,
            "label": last_item.get("label") or drafting_label(tool),
            "tool": tool or None,
        }
    return None


class NotebookChatService:
    """Prepare and run notebook chat turns.

    Runtime collaborators are injectable for tests; in production they default
    to the settings-configured generator provider, OpenAlex client, Brave web
    search, database persistence services, and the channel-layer event
    publisher (see ``events``) that nudges subscribed WebSocket clients as a
    turn advances.
    """

    def __init__(
        self,
        *,
        provider=None,
        oa_client: OpenAlex | None = None,
        web_search_client=None,
        grant_toolset_factory=None,
        researcher_profile_toolset_factory=None,
        people_search_toolset_factory=PeopleSearchToolset,
        chat_service: AgentChatService | None = None,
        conversation_service: AgentConversationService | None = None,
        note_conversation_service: NoteAgentConversationService | None = None,
        context_service: AgentContextService | None = None,
        cancel_service: AgentExecutionCancelService | None = None,
        liveness_service: AgentExecutionLivenessService | None = None,
        config: NotebookChatConfig | None = None,
        event_publisher: ConversationEventPublisher | None = None,
        stream_store: ExecutionStreamStore | None = None,
        note_creation_service: NoteCreationService | None = None,
        file_service: AgentFileService | None = None,
        page_image_service: PageImageService | None = None,
        web_fetch_service: WebFetchService | None = None,
        screening_service: MessageScreeningService | None = None,
        workflow: str = WORKFLOW,
        workflows: Mapping[str, ChatWorkflow] | None = None,
    ):
        self.workflow = workflow
        # ``None`` looks workflows up in the default registry, per turn.
        self._workflows = workflows
        self._provider = provider
        self._oa_client = oa_client
        self._web_search_client = web_search_client
        self._grant_toolset_factory = (
            GrantSearchToolset
            if grant_toolset_factory is None
            else grant_toolset_factory
        )
        self._researcher_profile_toolset_factory = (
            ResearcherProfileToolset
            if researcher_profile_toolset_factory is None
            else researcher_profile_toolset_factory
        )
        self._people_search_toolset_factory = people_search_toolset_factory
        self.chat = AgentChatService() if chat_service is None else chat_service
        self.conversations = (
            AgentConversationService()
            if conversation_service is None
            else conversation_service
        )
        self.note_conversations = (
            NoteAgentConversationService()
            if note_conversation_service is None
            else note_conversation_service
        )
        self.contexts = (
            AgentContextService() if context_service is None else context_service
        )
        self.cancels = (
            AgentExecutionCancelService() if cancel_service is None else cancel_service
        )
        self.liveness = (
            AgentExecutionLivenessService()
            if liveness_service is None
            else liveness_service
        )
        self.events = (
            ConversationEventPublisher() if event_publisher is None else event_publisher
        )
        self.streams = ExecutionStreamStore() if stream_store is None else stream_store
        self.note_creation = (
            NoteCreationService()
            if note_creation_service is None
            else note_creation_service
        )
        self.files = AgentFileService() if file_service is None else file_service
        self.page_images = (
            PageImageService() if page_image_service is None else page_image_service
        )
        self.web_fetch = (
            WebFetchService() if web_fetch_service is None else web_fetch_service
        )
        self.screening = (
            MessageScreeningService()
            if screening_service is None
            else screening_service
        )
        self._config = config

    @property
    def config(self) -> NotebookChatConfig:
        return self._config or NotebookChatConfig.from_settings()

    # -- request path -----------------------------------------------------

    def get_conversation(
        self, note: Note, user, conversation_id: int
    ) -> AgentConversation | None:
        """The user's notebook chat ``conversation_id`` on ``note``, if any.

        Scoped to the note, the requesting user, and this workflow, so a
        conversation id belonging to another user, another note, or another
        workflow does not resolve -- the API turns that ``None`` into a 404.
        """
        return (
            self.note_conversations.for_note(note)
            .filter(workflow=self.workflow, user=user, id=conversation_id)
            .first()
        )

    def list_conversations(self, note: Note, user) -> list[dict]:
        """The user's chats on ``note``, newest activity first.

        A listing projection, deliberately not ``representation``: one query
        with a bounded preview of each chat's newest message, instead of
        walking every conversation's executions and running publication
        repair. ``has_active_turn`` is what lets a chat picker show a spinner
        without fetching any chat's full state.
        """
        conversations = self.listing(
            self.note_conversations.for_note(note).filter(
                workflow=self.workflow, user=user
            )
        )
        return [
            {
                "id": conversation.id,
                "title": conversation.title,
                "created_date": conversation.created_date,
                "updated_date": conversation.updated_date,
                "last_message_preview": conversation.last_message_preview,
                "has_active_turn": conversation.has_active_turn,
            }
            for conversation in conversations
        ]

    def latest_conversation_id_subquery(self, user) -> Subquery:
        """For annotating a queryset of notes: the id of ``user``'s chat on
        each that ``list_conversations`` would list first, or null when they
        have none on it.
        """
        return self.note_conversations.latest_conversation_id_subquery(
            OuterRef("pk"), user=user, workflow=self.workflow
        )

    @staticmethod
    def listing(conversations):
        """Annotate a conversation queryset for a chat picker, in one query."""
        last_message = (
            AgentConversationMessage.objects.filter(
                conversation=OuterRef("pk"), is_active=True
            )
            .order_by("-sequence")
            .annotate(preview=Left("content", LIST_PREVIEW_CHARS))
            .values("preview")[:1]
        )
        return conversations.annotate(
            last_message_preview=Subquery(last_message),
            has_active_turn=Exists(
                AgentExecution.objects.filter(
                    conversation=OuterRef("pk"),
                    status__in=[
                        AgentExecution.Status.PENDING,
                        AgentExecution.Status.RUNNING,
                    ],
                )
            ),
        )

    def representation(
        self, conversation: AgentConversation, *, activity_scope: str = ACTIVITY_ALL
    ) -> dict:
        """The chat representation plus each turn's public activity feed.

        Activity is a notebook-chat presentation concern layered onto the
        workflow-neutral chat payload, so the generic service stays free of
        tool-specific knowledge.

        ``activity_scope`` trades completeness for cost. ``"all"`` projects
        activity for every execution and is what a client wants on first load.
        ``"live"`` projects it only for executions the client may not hold
        settled -- active turns, anything whose last transition happened
        within ``ACTIVITY_SETTLED_GRACE`` (settling, or a stuck answer
        publishing late: either re-renders the feed, and the turn can be
        displaced by a new message before the client's next poll), and the
        latest attempt. The rest **omit the ``activity`` key entirely**. An
        absent key means "unchanged, keep what you have"; it is deliberately
        not an empty list, which would be indistinguishable from a turn that
        used no tools. This is what keeps a poll from re-reading the whole
        conversation's trace payloads, which grow with every turn ever taken
        on the note.

        ``phase`` is present on every execution and is ``None`` for terminal
        ones, so a client reads "what is it doing" from one field either way.
        Every message carries ``attachments``, the files sent with it.
        """
        data = self.chat.representation(conversation)
        attachments = self.files.attachments_by_message(conversation)
        for message in data["messages"]:
            message["attachments"] = attachments.get(message["id"], [])
        active = {AgentExecution.Status.PENDING, AgentExecution.Status.RUNNING}
        executions = data["executions"]
        # Cards can be confirmed long after their tool activity has settled.
        # Include decisions even on polls that omit the cached activity.
        if conversation.workflow in (WORKFLOW, ASSISTANT_WORKFLOW) and executions:
            by_id = {execution["id"]: execution for execution in executions}
            decisions = OpenAlexCardDecision.objects.filter(
                execution_id__in=by_id.keys()
            ).values_list("execution_id", "intent", "outcomes")
            for execution_id, intent, outcomes in decisions:
                by_id[execution_id].setdefault("openalex_decisions", {})[intent] = (
                    outcomes
                )
        scoped_ids = (
            None
            if activity_scope == ACTIVITY_ALL
            else self._live_activity_ids(executions, active)
        )
        events = conversation_activity_events(conversation, execution_ids=scoped_ids)
        published_answers = {
            message["execution_id"]: message["content"]
            for message in data["messages"]
            if message["execution_id"] is not None
        }
        for execution in executions:
            execution_active = execution["status"] in active
            execution_events = events.get(execution["id"], [])
            stream = None
            if execution_active:
                # Present even when empty so reconnecting clients can replace
                # a stale transient preview with the current snapshot.
                stream = self._stream_snapshot(execution["id"])
                execution["stream"] = stream
            if scoped_ids is None or execution["id"] in scoped_ids:
                execution["activity"] = public_activity(
                    execution_events,
                    execution_active=execution_active,
                    # The final text is dropped only while the chat truly
                    # carries it. Publication is success-gated, so any other
                    # terminal status keeps the text here, and a succeeded run
                    # stuck on publication repair
                    # (``assistant_message_pending``) keeps it too until the
                    # repair lands. A superseded run reports not pending, so an
                    # answer a regeneration replaced stays out.
                    answer_published=(
                        execution["status"] == AgentExecution.Status.SUCCEEDED
                        and not execution["assistant_message_pending"]
                    ),
                    # The published text itself, so the presenter can tell the
                    # answer's own trace row from older narration a lost final
                    # trace write left misflagged as the answer.
                    published_answer=published_answers.get(execution["id"]),
                )
            execution["phase"] = execution_phase(
                execution_events,
                execution_active=execution_active,
                # A pending turn is waiting for a worker to claim it; only a
                # claimed one has model work for the phase to describe.
                execution_claimed=(
                    execution["status"] == AgentExecution.Status.RUNNING
                ),
            )
            # A live provider delta is newer than the last durable trace row.
            # It can therefore refine the coarse phase without becoming
            # durable state itself.
            stream_phase = _stream_phase(stream)
            if stream_phase is not None:
                execution["phase"] = stream_phase
        return data

    @staticmethod
    def _live_activity_ids(executions: list[dict], active: set) -> list[int]:
        """Executions whose activity a poll may not yet hold settled."""
        now = timezone.now()
        ids = set()
        for execution in executions:
            if execution["status"] in active:
                ids.add(execution["id"])
                continue
            # A terminal turn stays in scope for a grace period after its
            # last transition -- the *latest* of finishing and the final
            # heartbeat, because a stuck answer that publishes late stamps
            # ``last_activity_at`` and re-renders the turn no matter how long
            # ago it finished, and no request but the one that happened to
            # land it would otherwise know. Excluding a turn the moment it
            # stops being newest would likewise strand any client that did
            # not poll in between -- its cached feed would show the turn
            # mid-flight forever. A missing timestamp cannot prove the client
            # saw the settled feed, so it counts as fresh; that costs a walk
            # of one turn's rows, never correctness.
            transitions = [
                at
                for at in (execution["finished_at"], execution["last_activity_at"])
                if at is not None
            ]
            if not transitions or now - max(transitions) <= ACTIVITY_SETTLED_GRACE:
                ids.add(execution["id"])
        if executions:
            # Ordered by attempt, so the last entry is the newest turn. Its feed
            # is what the client is watching, and on the poll that catches it
            # finishing this is the only chance to hand over the settled version.
            ids.add(executions[-1]["id"])
        return sorted(ids)

    def create_conversation(
        self, note: Note, user, title: str = ""
    ) -> AgentConversation:
        """Create a new chat on ``note`` owned by ``user``.

        Any number of chats per (note, user) is expected, so concurrent
        creates are simply two new chats -- no serialization needed. Atomic so
        a conversation never outlives a failed note attachment.
        """
        with transaction.atomic():
            conversation = self.conversations.create(
                user=user, workflow=self.workflow, title=title
            )
            self.note_conversations.attach(conversation, note)
        return conversation

    def rename_conversation(
        self, conversation: AgentConversation, title: str
    ) -> AgentConversation:
        self.conversations.set_title(conversation, title)
        return conversation

    def delete_conversation(self, conversation: AgentConversation) -> None:
        """Remove the chat from every user-facing lookup. The note it is on
        is the user's and is not touched.

        Refused while a turn is running: the worker would keep writing to a
        chat the user can no longer see.
        """
        if conversation.executions.filter(
            status__in=[
                AgentExecution.Status.PENDING,
                AgentExecution.Status.RUNNING,
            ]
        ).exists():
            raise AgentConversationBusyError(
                "The assistant is still working on this conversation."
            )
        conversation.is_removed = True
        conversation.removed_date = timezone.now()
        conversation.save(update_fields=["is_removed", "removed_date", "updated_date"])

    def submit_message(
        self,
        note: Note | None,
        conversation: AgentConversation,
        text: str,
        *,
        model_ref: str | None = None,
        effort: str | None = None,
        thinking: str | None = None,
        temperature: float | None = None,
        file_ids: Collection[int] = (),
    ) -> AgentExecution:
        """Record the user's message on ``conversation`` and schedule the turn.

        ``conversation`` must have been resolved through ``get_conversation``
        so it is known to belong to ``note``. ``note`` is ``None`` for a
        note-less assistant conversation, whose turn runs with ``create_note``
        against the notes attached to it. A chat still untitled takes its
        name from this message: its text, or its files' names when it has
        none. ``model_ref`` selects the model for the first turn. Later turns
        reuse that model and effort; requesting a different provider, model,
        or effort raises ``ValueError``. ``file_ids`` are the user's READY
        uploads to attach; ``AgentFileError`` (a ``ValueError``) rejects the
        whole message when one cannot be.
        Raises ``ValueError`` on an oversized message, one with neither text
        nor files, or a model not in the selectable catalog, and lets
        ``AgentConversationBusyError`` propagate when a turn is already
        running on this conversation (the API maps it to a 409). Budget
        admission may also serialize work across the user's other chats.
        """
        text = (text or "").strip()
        if not text and not file_ids:
            raise ValueError("message must not be empty")
        config = self.config
        if len(text) > config.max_message_chars:
            raise ValueError(f"message exceeds {config.max_message_chars} characters")
        # Validated here, not only at the API boundary, so an execution can
        # never be prepared against a model the catalog does not offer. The
        # first execution pins the conversation's model; subsequent turns
        # inherit that snapshot even if the configured default or catalog
        # changes, and an explicit attempt to switch is rejected.
        selected_model = validate_model_ref(model_ref)
        # A turn or draft whose worker died would otherwise hold the busy
        # checks; its lapsed lease is what lets this request take its place.
        self.reclaim_lost_work(user=conversation.user)
        with transaction.atomic():
            # Keep model resolution in the same conversation lock as turn
            # preparation. Two first-message requests with different models
            # must not both observe an unpinned conversation.
            locked_conversation = AgentConversation.objects.select_for_update().get(
                id=conversation.id
            )
            if locked_conversation.executions.filter(
                status__in=[
                    AgentExecution.Status.PENDING,
                    AgentExecution.Status.RUNNING,
                ]
            ).exists():
                raise AgentConversationBusyError(
                    "agent conversation already has an active execution"
                )
            conversation_model = (
                locked_conversation.executions.exclude(model="")
                .order_by("attempt")
                .values_list("model", flat=True)
                .first()
            )
            if (
                conversation_model is not None
                and selected_model is not None
                and selected_model != conversation_model
            ):
                raise ValueError(
                    "model cannot be changed after a conversation has started"
                )
            policy = resolve_ai_tier(locked_conversation.user)
            model = (
                conversation_model or selected_model or resolve_default_model(policy)
            )
            previous_configuration = (
                locked_conversation.executions.order_by("-attempt")
                .values_list("configuration", flat=True)
                .first()
            )
            if previous_configuration is not None:
                # Preserve the latest setting for chats that predate effort
                # locking. Older rows can omit the adapter's default.
                conversation_effort = previous_configuration.get("effort")
                if conversation_effort is None:
                    conversation_effort = default_effort(model)
                if effort is not None and effort != conversation_effort:
                    raise ValueError(
                        "effort cannot be changed after a conversation has started; "
                        "start a new conversation to use a different effort"
                    )
                effort = conversation_effort
            effort, thinking = effective_generation_options(
                policy, effort=effort, thinking=thinking
            )
            if effort is None:
                effort = default_effort(model)
            with atomic_turn_admission(
                locked_conversation.user,
                model,
                effort=effort,
                thinking=thinking,
            ):
                provider_name, model_id = split_model_ref(model)
                validate_generation_options(
                    provider_name,
                    model_id or "",
                    effort=effort,
                    thinking=thinking,
                    temperature=temperature,
                )

                configuration = {
                    "max_iterations": config.max_iterations,
                    "max_tokens": config.max_tokens,
                    "temperature": (
                        config.temperature if temperature is None else temperature
                    ),
                }
                # A recorded note pins the worker to it; its absence is what
                # marks the execution as a note-less turn.
                if note is not None:
                    configuration["note_id"] = note.id
                if effort is not None:
                    configuration["effort"] = effort
                if thinking is not None:
                    configuration["thinking"] = thinking

                # Pin the choice for the prompt and both tools at submission.
                if locked_conversation.workflow in (WORKFLOW, ASSISTANT_WORKFLOW):
                    selected = ResearcherProfile.selected_author_ids(
                        locked_conversation.user_id
                    )
                    if selected:
                        configuration["openalex_author_ids"] = selected

                prepared = self.chat.prepare_turn(
                    locked_conversation,
                    text,
                    pending=True,
                    provider=provider_name,
                    model=model,
                    configuration=configuration,
                    system_prompt=self._system_prompt_for(
                        locked_conversation,
                        note,
                        configuration.get("openalex_author_ids"),
                    ),
                )
                attached = self.files.attach(prepared.human_message, file_ids)
                # Held until a worker claims the turn and takes over renewal.
                prepared.execution.usage_reservation_expires_at = claim_deadline()
                prepared.execution.save(
                    update_fields=["usage_reservation_expires_at", "updated_date"]
                )
        execution = prepared.execution
        # After prepare_turn so a refused turn (busy, for instance) names
        # nothing; the filtered update keeps a concurrent rename authoritative.
        # A message of files alone is named after them.
        title = text or ", ".join(file.filename for file in attached)
        self.conversations.set_title_if_blank(conversation, _derive_title(title))
        # Publish before scheduling: under autocommit both run immediately in
        # this order, keeping turn_queued ahead of anything the worker or a
        # synchronous broker refusal publishes.
        self.events.publish(conversation.id, execution.id, TURN_QUEUED)
        transaction.on_commit(lambda: self._schedule_turn(execution.id))
        return execution

    def cancel_active_turn(
        self, conversation: AgentConversation
    ) -> AgentExecution | None:
        """Stop the conversation's in-flight turn; ``None`` if none was running.

        Cancellation is cooperative: the worker is not interrupted here, it
        notices at its next durable write and unwinds. The turn's status is
        ``CANCELLED`` immediately even though a model call may still be in
        flight. Nothing the worker does afterwards can revive the row -- every
        terminal transition in the recorder is guarded on ``RUNNING``. Clients
        likewise treat terminal status as authoritative and ignore any
        best-effort preview delta already in flight.
        """
        execution = (
            conversation.executions.filter(
                status__in=[
                    AgentExecution.Status.PENDING,
                    AgentExecution.Status.RUNNING,
                ]
            )
            .order_by("-attempt")
            .first()
        )
        if execution is None:
            return None
        if not self.cancels.cancel(execution):
            return None
        try:
            self.streams.clear(execution.id)
        except Exception:  # noqa: BLE001 - preview cleanup is optional
            logger.warning(
                "notebook chat stream clear failed during cancellation (execution=%s)",
                execution.id,
                exc_info=True,
            )
        # The worker's durable writes stop once the row is terminal. A preview
        # delta already in flight is harmless because clients give this
        # terminal transition precedence for the execution.
        self.events.publish(conversation.id, execution.id, TURN_CANCELLED)
        return execution

    def reclaim_lost_turns(self, *, user=None) -> list[AgentExecution]:
        """Fail turns whose worker stopped heartbeating, and tell their chats.

        Sealing is the liveness service's; this adds what the worker would have
        done had it failed the turn itself: drop the transient preview and
        publish the terminal event.
        """
        reclaimed = self.liveness.reclaim_lost(user=user)
        for execution in reclaimed:
            try:
                self.streams.clear(execution.id)
            except Exception:  # noqa: BLE001 - preview cleanup is optional
                logger.warning(
                    "notebook chat stream clear failed while reclaiming turn %s",
                    execution.id,
                    exc_info=True,
                )
            self.events.publish(execution.conversation_id, execution.id, TURN_FAILED)
        return reclaimed

    def reclaim_lost_work(self, *, user) -> None:
        """Fail the user's lost turns and drafts; either kind holds admission."""
        # Imported here, not at module top: ``proposal_draft`` reclaims turns
        # through this service, so a top-level import would be a cycle.
        from research_ai.services.proposal_draft.liveness_service import (
            ProposalDraftLivenessService,
        )

        self.reclaim_lost_turns(user=user)
        ProposalDraftLivenessService().reclaim_lost(user=user)

    def _schedule_turn(self, execution_id: int) -> None:
        """Queue the worker turn, failing the execution if the broker refuses.

        A ``PENDING`` row with no task behind it would hold the
        conversation's busy check forever; claiming and failing it instead
        lets the user simply send their message again.
        """
        # Imported here, not at module top: ``tasks`` imports this service, so
        # a top-level import would be a cycle.
        from research_ai.tasks import run_notebook_chat_turn_task

        try:
            run_notebook_chat_turn_task.delay(execution_id)
        except Exception as exc:  # noqa: BLE001 - any enqueue failure
            logger.exception("could not queue notebook chat turn %s", execution_id)
            execution = AgentExecution.objects.filter(id=execution_id).first()
            recorder = (
                self.chat.executions.claim_pending(execution)
                if execution is not None
                else None
            )
            if recorder is not None:
                self._publishing_recorder(recorder, execution).on_run_failed(exc)

    # -- worker path ------------------------------------------------------

    def run_turn(self, execution_id: int) -> dict:
        """Drive one prepared execution to a terminal state.

        Everything the turn needs is rebuilt from the execution row, so the
        worker shares no in-memory state with the request that prepared it.
        Idempotent on redelivery: only the delivery that claims the
        ``PENDING`` row runs it; every other delivery is skipped.
        """
        execution = AgentExecution.objects.select_related(
            "conversation", "conversation__user", "trigger_message"
        ).get(id=execution_id)
        recorder = self.chat.executions.claim_pending(
            execution,
            initial_prompt_provenance=AgentExecutionMessage.Provenance.HUMAN,
        )
        if recorder is None:
            logger.info(
                "notebook chat turn %s skipped: status is %s",
                execution_id,
                execution.status,
            )
            return {"execution_id": execution.id, "skipped": True}
        # Every durable write and terminal transition below flows through the
        # recorder, so wrapping it here is what pushes the whole turn's
        # progress to subscribed clients.
        recorder = self._publishing_recorder(recorder, execution)
        # Renews the budget lease from its own thread until the turn returns,
        # whatever the loop is blocked on; a dead worker's lease simply lapses.
        with ReservationHeartbeat((execution,)) as heartbeat:
            try:
                return self._run_turn(execution, recorder, heartbeat)
            except Exception as exc:
                # Terminal safety net: whatever escapes before or around the
                # agent loop (provider resolution, toolset build, a bug) still
                # lands the execution in FAILED -- a row stuck RUNNING blocks
                # every later turn on the conversation.
                logger.exception("notebook chat turn %s crashed", execution.id)
                if not recorder.terminal_observed:
                    try:
                        recorder.on_run_failed(exc)
                    except Exception:  # noqa: BLE001 - keep the original failure
                        logger.warning(
                            "could not finalize crashed notebook chat turn",
                            exc_info=True,
                        )
                return {"execution_id": execution.id, "error": str(exc)}

    def _run_turn(
        self, execution: AgentExecution, recorder, heartbeat: ReservationHeartbeat
    ) -> dict:
        conversation = execution.conversation
        trigger = execution.trigger_message
        stored_configuration = execution.configuration or {}
        # The note the turn was submitted on, when it was. A recorded id that
        # no longer resolves is a broken row; no id at all is a note-less
        # assistant turn, which works on whatever notes the chat has created.
        pinned_note_id = stored_configuration.get("note_id")
        note = (
            self._note_for(conversation, pinned_note_id)
            if pinned_note_id is not None
            else None
        )
        note_missing = pinned_note_id is not None and note is None
        if note_missing or conversation.user is None or trigger is None:
            error = AgentRunError(
                "notebook chat execution is missing its note, user, or message"
            )
            recorder.on_run_failed(error)
            return {"execution_id": execution.id, "error": str(error)}
        # A workflow with its own turn setup; ``None`` for notebook and
        # assistant turns, which the engine composes itself.
        chat_workflow = self._chat_workflow(conversation.workflow)
        screening = self.screening if chat_workflow is None else chat_workflow.screening
        if self._rejects_message(trigger, note, screening=screening):
            error = MessageRejectedError(
                f"chat message {trigger.id} was flagged as spam or off-purpose"
            )
            recorder.on_run_failed(error)
            return {"execution_id": execution.id, "error": str(error)}

        provider_options = {
            key: stored_configuration[key]
            for key in ("effort", "thinking")
            if key in stored_configuration
        }
        provider = self._provider or resolve_provider(
            execution.model or None,
            native_tools=(
                frozenset({"web_search"})
                if chat_workflow is None
                else chat_workflow.native_tools
            ),
            # One per turn: it keeps the images the turn's requests re-send.
            image_loader=PrivateStorageImageLoader(),
            refusal_fallback=True,
            **provider_options,
        )
        # Decides the delivery plan and the page tool; the adapter agrees.
        vision = _takes_images(execution.model)
        context = (
            self.contexts.reconstruct(execution.context_parent)
            if execution.context_parent_id
            else []
        )
        # Planned once per turn, within what the context already carries: a
        # retried turn starts from the same context, so it plans the same.
        used = attachment_usage(context)
        attachments = self.files.message_attachments(trigger, vision=vision, used=used)
        images, unshown_pages = self._attached_page_images(attachments)
        # What the page tool can still show: the pages attached here count too.
        page_image_room = self.files.delivery_config.page_images_left(used)
        page_image_room -= len(images)
        if page_image_room > 0:
            # An attached page that failed to render left room the plan spent.
            attachments = [_pages_on_request(item) for item in attachments]
        oa_client = self._oa_client or OpenAlex()
        # Read back from the durable rows, which hold every message so far.
        web_fetch_toolset = WebFetchToolset(
            conversation=conversation,
            context=lambda: self.contexts.reconstruct(execution),
            service=self.web_fetch,
            pages_tool=vision,
        )
        attachment_toolset = AttachmentToolset(
            conversation=conversation,
            page_images=self.page_images if vision else None,
            # At zero the tool is still offered, and refuses.
            page_image_room=page_image_room,
        )
        if chat_workflow is not None:
            linked_notes = []
            note_toolset = None
            toolset = chat_workflow.build_toolset(
                WorkflowTurn(
                    conversation=conversation,
                    oa_client=oa_client,
                    attachment_toolset=attachment_toolset,
                    web_fetch_toolset=web_fetch_toolset,
                    native_tool_names=provider.native_tool_names,
                )
            )
        else:
            # One read, so the prompt lists exactly the notes the tools allow.
            linked_notes = self._linked_notes(conversation) if note is None else []
            note_toolset = self._note_toolset(conversation, note, linked_notes)
            toolset = self._notebook_toolset(
                conversation,
                note,
                note_toolset,
                selected_author_ids=stored_configuration.get("openalex_author_ids"),
                oa_client=oa_client,
                web_fetch_toolset=web_fetch_toolset,
                attachment_toolset=attachment_toolset,
                native_tool_names=provider.native_tool_names,
            )
        config = self._turn_config(execution)
        accounting_provider, accounting_model = split_model_ref(execution.model)
        budget_recorder = AgentLoopBudgetRecorder(
            user=conversation.user,
            # From the row, not ``self.workflow``: one worker task runs turns
            # for every workflow and must account each to its own feature.
            feature=conversation.workflow or self.workflow,
            provider=execution.provider or accounting_provider,
            model_id=accounting_model or "",
            recorder=recorder,
            execution=execution,
            heartbeat=heartbeat,
        )
        agent = AgentService(
            provider=provider, max_iterations=config.max_iterations
        ).create_agent(
            toolset,
            system_prompt=execution.system_prompt,
            max_tokens=config.max_tokens,
            temperature=config.temperature,
            recorder=budget_recorder,
        )

        prompt = trigger.content
        preamble = attachment_preamble(
            attachments, unshown_pages=unshown_pages, files_only=not prompt
        )
        if preamble:
            prompt = f"{preamble}\n\n{prompt}" if prompt else preamble
        # The user may have edited a note between turns; the model's earlier
        # reads (and version ids) of it would otherwise look current.
        notice = (
            note_toolset.changed_notes_notice(context)
            if note_toolset is not None
            else None
        )
        if notice:
            prompt = f"{notice}\n\n{prompt}"
        # Listed here, not in the system prompt, so creating or renaming a
        # note leaves the cached prompt prefix unchanged.
        notes_notice = build_created_notes_notice(linked_notes)
        if notes_notice:
            prompt = f"{notes_notice}\n\n{prompt}"
        # What changed outside this chat's turns, as the workflow tells it.
        turn_notice = getattr(chat_workflow, "turn_notice", None)
        workflow_notice = turn_notice(conversation, trigger) if turn_notice else None
        if workflow_notice:
            prompt = f"{workflow_notice}\n\n{prompt}"
        try:
            result = agent.continue_conversation(context, prompt, images=images)
        except AgentRunError as exc:
            # The loop already recorded the failure (status, error fields,
            # partial trace) through the recorder; report, don't re-raise.
            logger.warning("notebook chat turn %s failed: %s", execution.id, exc)
            return {"execution_id": execution.id, "error": str(exc)}
        return {
            "execution_id": execution.id,
            "stop_reason": result.stop_reason,
            "iterations": result.iterations,
            "final_text": result.final_text,
        }

    def _rejects_message(
        self,
        message: AgentConversationMessage,
        note: Note | None,
        *,
        screening: MessageScreeningService | None = None,
    ) -> bool:
        # A screening failure lets the message through; it must never fail the turn.
        screening = self.screening if screening is None else screening
        try:
            return screening.rejects(message, note=note)
        except Exception:  # noqa: BLE001
            logger.exception("could not screen chat message %s", message.id)
            return False

    def _attached_page_images(
        self, attachments: Sequence[Attachment]
    ) -> tuple[list[ImageBlock], dict[int, tuple[int, ...]]]:
        """Images of the pages sent with the message, in file then page order.

        Also, by file id, the pages that could not be rendered.
        """
        images: list[ImageBlock] = []
        unshown: dict[int, tuple[int, ...]] = {}
        for attachment in attachments:
            if attachment.delivery.page_images != PageImages.ATTACHED:
                continue
            file = attachment.file
            pages = range(1, page_image_count(file) + 1)
            try:
                rendered = self.page_images.images(file, pages)
            except Exception:  # the turn goes on with the file's text
                logger.exception("no page images for agent file %s", file.id)
                unshown[file.id] = tuple(pages)
                continue
            images.extend(rendered.images)
            if rendered.failed:
                unshown[file.id] = rendered.failed
        return images, unshown

    def _publishing_recorder(
        self, recorder, execution: AgentExecution
    ) -> PublishingRecorder:
        """Wrap ``recorder`` so its writes nudge the chat's WebSocket group.

        A chat workflow with ``hides_thinking(conversation)`` returning true
        keeps the model's reasoning out of the stream preview.
        """
        conversation = execution.conversation
        chat_workflow = self._chat_workflow(conversation.workflow)
        hides_thinking = getattr(chat_workflow, "hides_thinking", None)
        return PublishingRecorder(
            recorder,
            self.events,
            conversation_id=execution.conversation_id,
            execution_id=execution.id,
            stream_store=self.streams,
            hide_thinking=bool(hides_thinking and hides_thinking(conversation)),
        )

    def _stream_snapshot(self, execution_id: int) -> dict | None:
        """Read an optional transient preview without breaking durable chat reads."""
        try:
            return self.streams.get(execution_id)
        except Exception:  # noqa: BLE001 - stream recovery is best-effort
            logger.warning(
                "notebook chat stream read failed (execution=%s)",
                execution_id,
                exc_info=True,
            )
            return None

    def _turn_config(self, execution: AgentExecution) -> NotebookChatConfig:
        """The knobs this turn was submitted with, not today's settings.

        A settings change while the turn sat queued must not make the
        execution's recorded configuration lie about the run; current
        settings only fill keys the stored snapshot lacks.
        """
        stored = execution.configuration or {}
        defaults = self.config
        # Built field-by-field rather than via dataclasses.replace so the
        # value is statically a NotebookChatConfig, not a bare dataclass.
        # Presence check, not ``is not None``: a stored null is a recorded
        # choice (max_tokens null = the model's own ceiling), not a gap.
        return NotebookChatConfig(
            **{
                field: (stored[field] if field in stored else getattr(defaults, field))
                for field in ("max_iterations", "max_tokens", "temperature")
            },
            max_message_chars=defaults.max_message_chars,
        )

    def _notebook_toolset(
        self,
        conversation: AgentConversation,
        note: Note | None,
        note_toolset: NoteToolset,
        *,
        selected_author_ids: list[str] | None,
        oa_client: OpenAlex,
        web_fetch_toolset: WebFetchToolset,
        attachment_toolset: AttachmentToolset,
        native_tool_names: frozenset[str],
    ):
        """The notebook and assistant chats' toolset for one turn."""
        return compose_notebook_toolset(
            note_toolset=note_toolset,
            user_profile_toolset=UserProfileToolset(
                user=conversation.user, selected_author_ids=selected_author_ids
            ),
            researcher_profile_toolset=self._researcher_profile_toolset_factory(
                user=conversation.user, selected_author_ids=selected_author_ids
            ),
            grant_toolset=self._grant_toolset_factory(user=conversation.user),
            selected_rfp_toolset=(
                SelectedRFPToolset(note=note, user=conversation.user)
                if note is not None and note.document_type == PREREGISTRATION
                else None
            ),
            # A note-less chat can create proposal notes, so it can read them too.
            proposal_details_toolset=(
                ProposalDetailsToolset(
                    user=conversation.user, get_note=note_toolset.get_readable_note
                )
                if note is None or note.document_type == PREREGISTRATION
                else None
            ),
            # A note-less chat can create RFP notes, so it always gets the form.
            rfp_details_toolset=(
                RFPDetailsToolset(
                    user=conversation.user, get_note=note_toolset.get_readable_note
                )
                if note is None or note.document_type == GRANT
                else None
            ),
            # Only a proposal or RFP has a generated cover.
            cover_image_toolset=(
                CoverImageToolset(
                    note=note, conversation=conversation, user=conversation.user
                )
                if note is not None and note.document_type in (PREREGISTRATION, GRANT)
                else None
            ),
            # Unlike the profile builder, the chat lists closed-access works too.
            openalex_toolset=OpenAlexToolset(
                client=oa_client, open_access_only_default=False
            ),
            citation_toolset=CitationToolset(oa_client=oa_client),
            web_search_toolset=NotebookWebSearchToolset(client=self._web_search_client),
            web_fetch_toolset=web_fetch_toolset,
            attachment_toolset=attachment_toolset,
            # Staff-only while its result quality and cost are being judged.
            people_search_toolset=(
                self._people_search_toolset_factory(oa_client=oa_client)
                if resolve_ai_tier(conversation.user).name == "privileged"
                else None
            ),
            native_tool_names=native_tool_names,
        )

    def _chat_workflow(self, name: str) -> ChatWorkflow | None:
        """The workflow with its own turn setup called ``name``, if any."""
        if self._workflows is not None:
            return self._workflows.get(name)
        return default_chat_workflow(name)

    def _system_prompt_for(
        self,
        conversation: AgentConversation,
        note: Note | None,
        selected_author_ids: list[str] | None,
    ) -> str:
        chat_workflow = self._chat_workflow(conversation.workflow)
        if chat_workflow is not None:
            return chat_workflow.system_prompt()
        return self._system_prompt(note) + build_profile_notice(selected_author_ids)

    @staticmethod
    def _system_prompt(note: Note | None) -> str:
        if note is not None:
            return build_notebook_chat_system_prompt(note)
        return build_assistant_chat_system_prompt()

    def _note_toolset(
        self,
        conversation: AgentConversation,
        note: Note | None,
        linked_notes: Sequence[Note],
    ) -> NoteToolset:
        """Note tools scoped to the routed note, or to the chat's own notes.

        A note-less turn may create notes; each one is attached to the
        conversation as it is created, so it stays in scope for later turns
        and for a listing of what the chat produced.
        """
        if note is not None:
            return NoteToolset(user=conversation.user, note_ids={note.id})
        return NoteToolset(
            user=conversation.user,
            note_ids={linked.id for linked in linked_notes},
            note_creator=lambda title, document_type: self._create_note(
                conversation, title, document_type
            ),
        )

    def _create_note(
        self, conversation: AgentConversation, title: str, document_type: str
    ) -> Note:
        with transaction.atomic():
            note = self.note_creation.create_private_note(
                created_by=conversation.user,
                title=title,
                document_type=document_type,
            )
            self.note_conversations.attach(conversation, note)
        return note

    @staticmethod
    def _linked_notes(conversation: AgentConversation) -> list[Note]:
        """Live notes attached to ``conversation``, oldest first."""
        return [
            link.note
            for link in conversation.note_links.filter(
                note__unified_document__is_removed=False
            )
            .select_related("note")
            .order_by("id")
        ]

    def _note_for(self, conversation: AgentConversation, note_id: int) -> Note | None:
        """The attached note ``note_id``, or ``None`` if it is not linked."""
        link = (
            conversation.note_links.filter(note_id=note_id)
            .select_related("note")
            .first()
        )
        return link.note if link else None
