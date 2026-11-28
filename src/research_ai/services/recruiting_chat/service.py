"""ResearchHub Recruiting chats, workflow ``recruiting_chat``.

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
recruiter through ``update_filters``. A recruiter's change drops whoever now
fails, writes a ``Filters changed: ...`` line into the chat as the
recruiter's own message, and makes that line the trigger of one ordinary
turn that refills the list; when the daily budget is spent, the line is
written without a turn.
"""

from django.db import transaction

from research_ai.models import AgentConversation, AgentExecution
from research_ai.services.agent_persistence import AgentConversationBusyError
from research_ai.services.notebook_chat.service import (
    ACTIVITY_ALL,
    NotebookChatService,
)
from research_ai.services.recruiting_chat.filters import (
    changed_line,
    validate_filters,
)
from research_ai.services.recruiting_chat.list_service import (
    LIST_UPDATED,
    RecruitingListService,
)
from research_ai.services.recruiting_chat.pass_service import RecruitingPassService
from research_ai.services.recruiting_chat.workflow import (
    RECRUITING_WORKFLOW,
    RecruitingWorkflow,
)
from research_ai.services.usage_budget import UsageLimitExceededError

WORKFLOW = RECRUITING_WORKFLOW
REFILL_STARTED = "started"
REFILL_SKIPPED_BUDGET = "skipped_budget"
_ACTIVE = (AgentExecution.Status.PENDING, AgentExecution.Status.RUNNING)


class RecruitingChatService:
    """User-scoped recruiting chat operations over the shared turn engine.

    ``engine`` is injectable for tests. ``screening_service``,
    ``list_service``, ``people_search_toolset_factory``, ``pass_service`` and
    ``contact_service`` configure the recruiting turn; every other keyword
    argument is passed through to ``NotebookChatService``.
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
        **engine_kwargs,
    ):
        self.lists = RecruitingListService() if list_service is None else list_service
        self.passes = RecruitingPassService() if pass_service is None else pass_service
        if engine is None:
            workflow = RecruitingWorkflow(
                screening_service=screening_service,
                list_service=self.lists,
                people_search_toolset_factory=people_search_toolset_factory,
                pass_service=pass_service,
                contact_service=contact_service,
            )
            engine = NotebookChatService(
                workflow=WORKFLOW, workflows={WORKFLOW: workflow}, **engine_kwargs
            )
        self.engine = engine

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
        """Soft-delete the chat; refused while a turn is running."""
        self.engine.delete_conversation(conversation)

    def representation(
        self, conversation: AgentConversation, *, activity_scope: str = ACTIVITY_ALL
    ) -> dict:
        """The chat projection plus a summary of its list."""
        data = self.engine.representation(conversation, activity_scope=activity_scope)
        data["list"] = self.lists.summary(conversation)
        return data

    def submit_message(
        self, conversation: AgentConversation, text: str, **options
    ) -> AgentExecution:
        return self.engine.submit_message(None, conversation, text, **options)

    def cancel_active_turn(
        self, conversation: AgentConversation
    ) -> AgentExecution | None:
        return self.engine.cancel_active_turn(conversation)

    # -- the list -----------------------------------------------------------

    def get_list(self, conversation: AgentConversation) -> dict:
        return {
            "conversation_id": conversation.id,
            **self.lists.representation(conversation),
            "filters_editable": self.may_edit_filters(conversation.user),
        }

    # -- filters ------------------------------------------------------------

    def may_edit_filters(self, user) -> bool:
        """Editing filters by hand comes with extended access (a pass)."""
        return self.passes.is_extended(user)

    def update_filters(self, conversation: AgentConversation, data: object) -> dict:
        """Replace the search's filters with the recruiter's ``data``.

        Raises ``AgentConversationBusyError`` while a turn runs, before
        anything is validated or saved, and ``FiltersError`` for invalid
        filters. Otherwise saves them, drops whoever now fails from the list,
        and writes the ``Filters changed`` line: as the trigger of a refill
        turn (``refill: "started"``), or alone when the daily budget is spent
        (``"skipped_budget"``). ``UsageWorkInProgressError`` (too many of the
        user's requests in flight) undoes everything and propagates.
        """
        # A dead worker's turn would otherwise hold the busy check below.
        self.engine.reclaim_lost_work(user=conversation.user)
        with transaction.atomic():
            locked = AgentConversation.objects.select_for_update().get(
                id=conversation.id
            )
            if locked.executions.filter(status__in=_ACTIVE).exists():
                raise AgentConversationBusyError(
                    "agent conversation already has an active execution"
                )
            filters = validate_filters(data)
            change = self.lists.replace_filters(conversation, filters)
            line = changed_line(filters)
            try:
                self.engine.submit_message(None, conversation, line)
                refill = REFILL_STARTED
            except UsageLimitExceededError:
                self.engine.conversations.add_human_message(locked, line)
                refill = REFILL_SKIPPED_BUDGET
            self.engine.events.publish(conversation.id, None, LIST_UPDATED)
        return {
            "filters": change["filters"],
            "filters_from_brief": change["filters_from_brief"],
            "list": self.lists.summary(conversation),
            "refill": refill,
        }

    def remove_person(
        self, conversation: AgentConversation, openalex_id: str
    ) -> dict | None:
        """Take a person off the chat's list for good; ``None`` if not on it."""
        summary = self.lists.remove_person(conversation, openalex_id)
        if summary is not None:
            self.engine.events.publish(conversation.id, None, LIST_UPDATED)
        return summary

    def export_csv(self, conversation: AgentConversation) -> str:
        return self.lists.export_csv(conversation)

    # -- worker path --------------------------------------------------------

    def run_turn(self, execution_id: int) -> dict:
        return self.engine.run_turn(execution_id)
