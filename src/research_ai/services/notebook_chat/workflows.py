"""Workflows that run on the notebook chat engine with their own turn setup.

The engine (``NotebookChatService``) prepares, runs, records, streams and
bills every chat turn the same way. The notebook and assistant chats compose
their toolset, system prompt and message screen in the engine itself. Any
other chat workflow supplies those three through a ``ChatWorkflow``, looked up
by ``conversation.workflow`` -- one Celery task runs turns for every workflow,
so the choice has to come from the row, not from how the engine was built.

A workflow may also define ``hides_thinking(conversation)`` and
``turn_notice(conversation, trigger)``: a short text put before the message in
the model's prompt (never in the chat), or ``None``. It is how a turn hears of
what changed outside the chat's turns, with the system prompt left as it is.

To add a workflow: implement ``ChatWorkflow`` and return it from
``default_chat_workflow`` for its name.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from research_ai.models import AgentConversation
    from research_ai.services.agent import Toolset
    from research_ai.services.message_screening import MessageScreeningService
    from research_ai.services.notebook_chat.attachment_tools import (
        AttachmentToolset,
    )
    from research_ai.services.notebook_chat.web_fetch_tools import WebFetchToolset
    from utils.openalex import OpenAlex


@dataclass(frozen=True)
class WorkflowTurn:
    """What the engine hands a workflow to build one turn's toolset from.

    The attachment and web fetch toolsets are the engine's, set up for this
    turn's model (page images, fetch budget); a workflow takes them or not.
    """

    conversation: AgentConversation
    oa_client: OpenAlex
    attachment_toolset: AttachmentToolset
    web_fetch_toolset: WebFetchToolset
    native_tool_names: frozenset[str]


class ChatWorkflow(Protocol):
    """A chat workflow's own turn setup on the shared engine."""

    # Provider-side tools to request, e.g. ``{"web_search"}``; empty for none.
    native_tools: frozenset[str]

    @property
    def screening(self) -> MessageScreeningService:
        """Screens each user message before the model sees it."""
        ...

    def system_prompt(self) -> str:
        """The system prompt recorded on each turn when it is submitted."""
        ...

    def build_toolset(self, turn: WorkflowTurn) -> Toolset:
        """The tools one turn runs with."""
        ...


def default_chat_workflow(name: str) -> ChatWorkflow | None:
    """The registered workflow called ``name``; ``None`` for the engine's own."""
    # Imported here: the recruiting workflow builds on modules that import the
    # engine, so a top-level import would be a cycle.
    from research_ai.services.recruiting_chat.limits import RECRUITING_WORKFLOW
    from research_ai.services.recruiting_chat.workflow import RecruitingWorkflow

    if name == RECRUITING_WORKFLOW:
        return RecruitingWorkflow()
    return None
