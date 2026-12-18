"""Scientist Finder chats, workflow ``recruiting_chat``.

A user keeps any number of recruiting chats; each is one search, an
``AgentConversation`` scoped to its owner and resolved by id, with one ranked
list of researchers (``list_service``). Turns run on the notebook chat engine
like the assistant's, with the recruiting turn setup (``workflow``): its own
prompt, screen and tools. Chat titles come from the first message, as for the
assistant.

The chat representation carries the list's ``version``, and a ``set_list``
call in the activity feed carries the version it left, so a client knows when
to refetch the list. Removing a person by hand also publishes
``LIST_UPDATED`` to the chat's WebSocket group.

The search's filters are changed by the agent (``set_filters``) or by the
recruiter through ``update_filters``. A recruiter's change hides whoever now
fails and restores hidden people who pass again (see ``list_service``),
writes a ``Filters changed: ...`` line into the chat as the recruiter's own
message, and has the list refilled: by a background job where those are on
for the account (``refill_service``), else by one ordinary turn the line
triggers. When the daily budget is spent, the line is written and nothing
refills the list. A message the recruiter sends cancels the job. The model
reads only its own turns, so it is told of such a change by a notice on the
recruiter's next message (``RecruitingWorkflow.turn_notice``).

The recruiter's feedback (``feedback_service``) is for the team: a verdict
and comment on a listed person, which the list sends back as the person's
``feedback``, or a note about a search or the tool. None of it reaches the
agent or changes a list.

Free accounts are limited by ``access_service``: every route here that sends
list data to the browser cuts it to what the owner may see (``visibility``),
a person below the cut is "not on the list" for the person routes, messages
are checked under the conversation's lock before a turn is created, and a
chat whose list the owner sees only in part keeps the model's reasoning
(thinking, and the names and papers in tool details) out of its activity.
"""

from django.db import transaction

from research_ai.models import AgentConversation, AgentExecution
from research_ai.services.agent_persistence import AgentConversationBusyError
from research_ai.services.notebook_chat.service import (
    ACTIVITY_ALL,
    NotebookChatService,
)
from research_ai.services.recruiting_chat.access_service import (
    RecruitingAccessService,
    Visibility,
)
from research_ai.services.recruiting_chat.feedback_service import (
    RecruitingFeedbackService,
)
from research_ai.services.recruiting_chat.filters import (
    changed_line,
    validate_filters,
)
from research_ai.services.recruiting_chat.limits import RECRUITING_WORKFLOW
from research_ai.services.recruiting_chat.list_service import (
    LIST_UPDATED,
    RecruitingListService,
)
from research_ai.services.recruiting_chat.pass_service import RecruitingPassService
from research_ai.services.recruiting_chat.refill_service import (
    REFILL_JOB_STARTED,
    REFILL_NOT_NEEDED,
    REFILL_SKIPPED_BUDGET,
    REFILL_STARTED,
    RecruitingRefillService,
)
from research_ai.services.recruiting_chat.workflow import RecruitingWorkflow
from research_ai.services.usage_budget import UsageLimitExceededError

WORKFLOW = RECRUITING_WORKFLOW
_ACTIVE = (AgentExecution.Status.PENDING, AgentExecution.Status.RUNNING)
# Tool calls whose detail is the recruiter's own kind of text, safe to keep.
_SAFE_DETAIL_TOOLS = frozenset(
    {"find_people", "set_filters", "web_fetch", "search_institutions"}
)


def _redact(data: dict) -> None:
    """Keep what could name a hidden person out of a chat's activity.

    Drops reasoning (``thinking`` items and stream items), citation sources,
    and every tool detail but the recruiter's own kind of text. Narration and
    answers are the model's replies to the recruiter, which its prompt and
    the list tools keep to the people shown.
    """
    for execution in data.get("executions") or []:
        if "activity" in execution:
            execution["activity"] = _redacted_activity(execution["activity"])
        stream = execution.get("stream")
        if isinstance(stream, dict) and isinstance(stream.get("items"), list):
            stream["items"] = [
                item for item in stream["items"] if item.get("type") != "thinking"
            ]


def _redacted_activity(activity: list[dict]) -> list[dict]:
    """``activity`` without reasoning, and tool calls without sources or any
    detail but the recruiter's own kind of text."""
    kept = []
    for item in activity:
        if item.get("type") == "thinking":
            continue
        if item.get("type") == "tool_call":
            item.pop("sources", None)
            if item.get("tool") not in _SAFE_DETAIL_TOOLS:
                item.pop("detail", None)
        kept.append(item)
    return kept


class RecruitingChatService:
    """User-scoped recruiting chat operations over the shared turn engine.

    ``engine`` is injectable for tests. ``screening_service``,
    ``list_service``, ``people_search_toolset_factory``, ``pass_service`` and
    ``contact_service`` configure the recruiting turn, ``refill_service`` the
    background refills, ``feedback_service`` the recruiter's feedback; every
    other keyword argument is passed through to ``NotebookChatService``.
    """

    def __init__(
        self,
        *,
        engine: NotebookChatService | None = None,
        list_service: RecruitingListService | None = None,
        screening_service=None,
        people_search_toolset_factory=None,
        pass_service=None,
        contact_service=None,
        access_service: RecruitingAccessService | None = None,
        refill_service: RecruitingRefillService | None = None,
        feedback_service: RecruitingFeedbackService | None = None,
        **engine_kwargs,
    ):
        self.lists = RecruitingListService() if list_service is None else list_service
        self.passes = RecruitingPassService() if pass_service is None else pass_service
        self.feedback = (
            RecruitingFeedbackService(list_service=self.lists)
            if feedback_service is None
            else feedback_service
        )
        self.access = (
            RecruitingAccessService(pass_service=self.passes)
            if access_service is None
            else access_service
        )
        if engine is None:
            workflow = RecruitingWorkflow(
                screening_service=screening_service,
                list_service=self.lists,
                people_search_toolset_factory=people_search_toolset_factory,
                pass_service=pass_service,
                contact_service=contact_service,
                access_service=self.access,
            )
            engine = NotebookChatService(
                workflow=WORKFLOW, workflows={WORKFLOW: workflow}, **engine_kwargs
            )
        self.engine = engine
        self.refills = (
            RecruitingRefillService(list_service=self.lists, events=engine.events)
            if refill_service is None
            else refill_service
        )

    # -- chats --------------------------------------------------------------

    def get_conversation(self, user, conversation_id: int) -> AgentConversation | None:
        """The user's recruiting chat ``conversation_id``, if any."""
        return AgentConversation.objects.filter(
            workflow=WORKFLOW, user=user, id=conversation_id, is_removed=False
        ).first()

    def list_conversations(self, user) -> list[dict]:
        """The user's recruiting chats, newest activity first."""
        conversations = self.engine.listing(
            AgentConversation.objects.filter(
                workflow=WORKFLOW, user=user, is_removed=False
            ).order_by("-updated_date", "-id")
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

    def create_conversation(self, user, title: str = "") -> AgentConversation:
        return self.engine.conversations.create(
            user=user, workflow=WORKFLOW, title=title
        )

    def rename_conversation(
        self, conversation: AgentConversation, title: str
    ) -> AgentConversation:
        return self.engine.rename_conversation(conversation, title)

    def delete_conversation(self, conversation: AgentConversation) -> None:
        """Soft-delete the chat; refused while a turn is running. A refill job
        at work is cancelled."""
        with transaction.atomic():
            AgentConversation.objects.select_for_update().get(id=conversation.id)
            self.engine.delete_conversation(conversation)
            self.refills.cancel(conversation)

    def representation(
        self, conversation: AgentConversation, *, activity_scope: str = ACTIVITY_ALL
    ) -> dict:
        """The chat projection plus a summary of its list and ``access``.

        The list summary counts only the people the owner may see; while
        that is part of the list, the activity is redacted (``_redact``).
        """
        self.refills.settle(conversation)
        visibility = self.access.visibility(conversation)
        data = self.engine.representation(conversation, activity_scope=activity_scope)
        data["list"] = self.lists.summary(conversation, limit=visibility.limit)
        data["access"] = self.access.chat_access(conversation)
        if not visibility.full_access:
            _redact(data)
        return data

    def submit_message(
        self, conversation: AgentConversation, text: str, **options
    ) -> AgentExecution:
        """Queue the recruiter's message as a turn, within the account's limits.

        Raises ``RecruitingLimitError`` (nothing created, nothing reserved)
        when a free account's limit refuses it; the check and the turn share
        the conversation's lock, so concurrent sends cannot both pass. A
        refill job at work is cancelled under that lock too, so the turn
        never runs beside one.
        """
        # A dead worker's turn would otherwise hold the engine's busy check.
        self.engine.reclaim_lost_work(user=conversation.user)
        self.refills.settle(conversation)
        with transaction.atomic():
            locked = AgentConversation.objects.select_for_update().get(
                id=conversation.id
            )
            # Before anything touches the list, as email lookups lock them.
            self.refills.lock_account(conversation.user)
            self.access.check_send(locked)
            execution = self.engine.submit_message(None, conversation, text, **options)
            self.refills.cancel(locked)
            return execution

    def cancel_active_turn(
        self, conversation: AgentConversation
    ) -> AgentExecution | None:
        return self.engine.cancel_active_turn(conversation)

    # -- the list -----------------------------------------------------------

    def visibility(self, conversation: AgentConversation) -> Visibility:
        return self.access.visibility(conversation)

    def get_list(self, conversation: AgentConversation) -> dict:
        """The list as its owner may see it (see ``access_service``)."""
        self.refills.settle(conversation)
        visibility = self.access.visibility(conversation)
        # Read before the list, so no reason is waited for after the job's end.
        refill = self.refills.state(conversation)
        representation = self.lists.representation(
            conversation, limit=visibility.limit, refilling=refill.running
        )
        feedback = self.feedback.for_people(conversation)
        for person in representation["people"]:
            person["feedback"] = feedback.get(person["openalex_id"])
        return {
            "conversation_id": conversation.id,
            **representation,
            "filters_editable": self.may_edit_filters(conversation.user),
            "refill": refill.as_dict(),
        }

    # -- feedback -----------------------------------------------------------

    def set_person_feedback(
        self, conversation: AgentConversation, openalex_id: str, data: object
    ) -> dict | None:
        """Save the owner's feedback on one person they can see; ``None`` once
        cleared. Raises as ``RecruitingFeedbackService.set_person_feedback``."""
        limit = self.access.visibility(conversation).limit
        return self.feedback.set_person_feedback(
            conversation, openalex_id, data, limit=limit
        )

    def add_feedback_note(
        self, user, data: object, conversation: AgentConversation | None = None
    ) -> None:
        """Keep a note about the search, or about the tool without one.
        Raises ``FeedbackError`` for a body it does not accept."""
        limit = (
            None if conversation is None else self.access.visibility(conversation).limit
        )
        self.feedback.add_note(user, data, conversation=conversation, limit=limit)

    # -- filters ------------------------------------------------------------

    def may_edit_filters(self, user) -> bool:
        """Editing filters by hand comes with extended access (a pass)."""
        return self.passes.is_extended(user)

    def update_filters(self, conversation: AgentConversation, data: object) -> dict:
        """Replace the search's filters with the recruiter's ``data``.

        Raises ``AgentConversationBusyError`` while a turn runs, before
        anything is validated or saved, and ``FiltersError`` for invalid
        filters. Otherwise saves them, hides whoever now fails, restores the
        hidden people who pass again and need no recheck, and writes the
        ``Filters changed`` line. ``refill`` says how the list is refilled:

        - With jobs on for the account and what one needs saved:
          ``"job_started"``, ``"not_needed"``, ``"skipped_budget"`` or
          ``"skipped_limit"`` (see ``refill_service``).
        - Otherwise the line is the trigger of a refill turn (``"started"``),
          or stands alone when the daily budget is spent
          (``"skipped_budget"``). ``UsageWorkInProgressError`` (too many of
          the user's requests in flight) undoes everything and propagates.

        A job at work is cancelled either way.
        """
        # A dead worker's turn would otherwise hold the busy check below.
        self.engine.reclaim_lost_work(user=conversation.user)
        self.refills.settle(conversation)
        with transaction.atomic():
            locked = self._locked_idle(conversation)
            filters = validate_filters(data)
            # Only extended accounts get here; their turn makes it full access.
            self.refills.lock_account(conversation.user)
            self.access.mark_full_access(conversation, create=True)
            old = self.lists.filters(conversation)
            owed = self.refills.begin_change(locked)
            change = self.lists.replace_filters(conversation, filters)
            jobs = self.refills.is_enabled(conversation.user)
            if jobs and self.refills.is_possible(conversation):
                self._write_filter_line(locked)
                refill = self.refills.after_apply(locked, old, owed=owed)
            else:
                refill = self._refill_by_turn(locked)
                if refill == REFILL_SKIPPED_BUDGET and jobs:
                    self.refills.owe(locked)
                else:
                    self.refills.settle_owed(locked)
            self.engine.events.publish(conversation.id, None, LIST_UPDATED)
        return {
            "filters": change["filters"],
            "filters_from_brief": change["filters_from_brief"],
            "list": self.lists.summary(conversation),
            "refill": refill,
        }

    def retry_refill(self, conversation: AgentConversation) -> dict:
        """Start the refill the list still waits for (Try again).

        Raises ``AgentConversationBusyError`` while a turn runs, and
        ``UsageLimitExceededError`` when the daily budget is spent, changing
        nothing. ``refill`` is as for ``update_filters``: ``"job_started"``
        too when a job is at work already, and ``"not_needed"`` when the list
        waits for none.
        """
        self.engine.reclaim_lost_work(user=conversation.user)
        self.refills.settle(conversation)
        with transaction.atomic():
            locked = self._locked_idle(conversation)
            self.refills.lock_account(conversation.user)
            refill = self._retry(locked)
        return {"refill": refill, "list": self.lists.summary(conversation)}

    def _retry(self, conversation: AgentConversation) -> str:
        state = self.refills.state(conversation)
        if state.running:
            return REFILL_JOB_STARTED
        if not state.can_retry:
            return REFILL_NOT_NEEDED
        if self.refills.is_possible(conversation):
            return self.refills.retry(conversation)
        # A search with nothing saved for a job: a turn, as when it was asked.
        self._start_refill_turn(conversation)
        self.refills.settle_owed(conversation)
        return REFILL_STARTED

    @staticmethod
    def _locked_idle(conversation: AgentConversation) -> AgentConversation:
        """The chat, locked; ``AgentConversationBusyError`` while a turn runs."""
        locked = AgentConversation.objects.select_for_update().get(id=conversation.id)
        if locked.executions.filter(status__in=_ACTIVE).exists():
            raise AgentConversationBusyError(
                "agent conversation already has an active execution"
            )
        return locked

    def _filter_line(self, conversation: AgentConversation) -> str:
        return changed_line(self.lists.filters(conversation))

    def _write_filter_line(self, conversation: AgentConversation) -> None:
        """Write the ``Filters changed`` line without a turn."""
        message = self.engine.conversations.add_human_message(
            conversation, self._filter_line(conversation)
        )
        self.lists.record_filter_line(conversation, message.sequence)

    def _start_refill_turn(self, conversation: AgentConversation) -> None:
        """Write the line as the trigger of a turn that refills the list."""
        execution = self.engine.submit_message(
            None, conversation, self._filter_line(conversation)
        )
        self.lists.record_filter_line(conversation, execution.trigger_message.sequence)

    def _refill_by_turn(self, conversation: AgentConversation) -> str:
        try:
            self._start_refill_turn(conversation)
        except UsageLimitExceededError:
            self._write_filter_line(conversation)
            return REFILL_SKIPPED_BUDGET
        return REFILL_STARTED

    def remove_person(
        self, conversation: AgentConversation, openalex_id: str
    ) -> dict | None:
        """Take a person off the chat's list for good; ``None`` if not on it
        or not among the people the owner may see."""
        visibility = self.access.visibility(conversation)
        removed = self.lists.remove_person(
            conversation, openalex_id, limit=visibility.limit
        )
        if removed is None:
            return None
        self.engine.events.publish(conversation.id, None, LIST_UPDATED)
        # Removing one uses up one of a free account's visible places.
        return self.lists.summary(
            conversation, limit=self.access.visibility(conversation).limit
        )

    def export_csv(self, conversation: AgentConversation) -> str:
        """The list as CSV, only the people the owner may see."""
        limit = self.access.visibility(conversation).limit
        return self.lists.export_csv(conversation, limit=limit)

    # -- worker path --------------------------------------------------------

    def run_turn(self, execution_id: int) -> dict:
        return self.engine.run_turn(execution_id)
