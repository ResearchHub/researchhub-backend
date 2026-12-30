"""Conversation and notebook-association services."""

from django.db import transaction
from django.db.models import Q, Subquery

from research_ai.models import (
    AgentConversation,
    AgentConversationMessage,
    NoteAgentConversation,
)


class AgentConversationService:
    def create(
        self,
        *,
        user=None,
        workflow: str = "",
        title: str = "",
    ) -> AgentConversation:
        return AgentConversation.objects.create(
            user=user,
            workflow=workflow,
            title=title,
        )

    def set_title(self, conversation: AgentConversation, title: str) -> None:
        conversation.title = title
        conversation.save(update_fields=["title", "updated_date"])

    def set_title_if_blank(self, conversation: AgentConversation, title: str) -> None:
        """Set a derived title unless one exists, without clobbering a rename.

        Filtered update rather than read-then-save: a concurrent rename and a
        first-message derivation race here, and the user's explicit title must
        win no matter which lands first.
        """
        updated = AgentConversation.objects.filter(id=conversation.id, title="").update(
            title=title
        )
        if updated:
            conversation.title = title

    def add_human_message(
        self, conversation: AgentConversation, content: str
    ) -> AgentConversationMessage:
        return self._add_message(
            conversation, AgentConversationMessage.Role.USER, content
        )

    def add_assistant_message(
        self, conversation: AgentConversation, content: str
    ) -> AgentConversationMessage:
        """Add a reply the server wrote: no execution made it, and no turn's
        context holds it."""
        return self._add_message(
            conversation, AgentConversationMessage.Role.ASSISTANT, content
        )

    @staticmethod
    def _add_message(
        conversation: AgentConversation, role: str, content: str
    ) -> AgentConversationMessage:
        with transaction.atomic():
            locked = AgentConversation.objects.select_for_update().get(
                id=conversation.id
            )
            message = AgentConversationMessage.objects.create(
                conversation=locked,
                sequence=locked.next_chat_sequence,
                role=role,
                content=content,
            )
            locked.next_chat_sequence += 1
            locked.save(update_fields=["next_chat_sequence", "updated_date"])
        return message


class NoteAgentConversationService:
    """Manage notebook-to-conversation associations."""

    def attach(self, conversation: AgentConversation, note) -> NoteAgentConversation:
        with transaction.atomic():
            link, _created = NoteAgentConversation.objects.get_or_create(
                note=note,
                conversation=conversation,
            )
        return link

    def for_note(self, note):
        return (
            AgentConversation.objects.filter(self._linked_to(note), is_removed=False)
            .distinct()
            .order_by("-updated_date", "-id")
        )

    def latest_conversation_id_subquery(self, note, *, user, workflow) -> Subquery:
        """A subquery for the id of ``user``'s ``workflow`` conversation on
        ``note`` with the newest activity, the one ``for_note`` lists first, or
        null when there is none. ``note`` may be an ``OuterRef``, to annotate
        each note of a queryset with it.
        """
        return Subquery(
            AgentConversation.objects.filter(
                self._linked_to(note), is_removed=False, user=user, workflow=workflow
            )
            .order_by("-updated_date", "-id")
            .values("id")[:1]
        )

    @staticmethod
    def _linked_to(note) -> Q:
        # The proposal relation is a deterministic recovery path if the
        # best-effort join-table write failed after the proposal was completed.
        return Q(note_links__note=note) | Q(proposal_draft__note=note)
