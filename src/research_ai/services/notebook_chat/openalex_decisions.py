"""Apply an explicit chat-card choice and save its receipt in one transaction."""

from django.db import transaction

from research_ai.models import AgentExecution, OpenAlexCardDecision
from research_ai.services.agent_persistence.activity import (
    ToolCallEvent,
    conversation_activity_events,
)
from research_ai.services.notebook_chat.researcher_profile_tools import (
    PROPOSE_OPENALEX_REMOVAL,
    SUGGEST_OPENALEX_RECORDS,
)
from research_ai.services.notebook_chat.service import ASSISTANT_WORKFLOW, WORKFLOW
from user.models import ResearcherProfile
from user.services.researcher_profile_service import (
    ResearcherProfileService,
    SelectionConflictError,
)

_CARD_TOOLS = {
    OpenAlexCardDecision.Intent.LINK: SUGGEST_OPENALEX_RECORDS,
    OpenAlexCardDecision.Intent.REMOVE: PROPOSE_OPENALEX_REMOVAL,
}


class InvalidCardError(Exception):
    pass


def _offered_ids(execution, intent):
    events = conversation_activity_events(
        execution.conversation, execution_ids=[execution.pk]
    )
    return {
        record["openalex_author_id"]
        for event in events.get(execution.pk, [])
        if isinstance(event, ToolCallEvent)
        and event.tool == _CARD_TOOLS[intent]
        and event.completed
        and not event.is_error
        for record in (event.result or {}).get("records", [])
    }


def _finished_execution(user, execution_id):
    """The user's own finished assistant turn; a running turn has no card yet."""
    execution = AgentExecution.objects.select_related("conversation").get(
        pk=execution_id,
        conversation__user=user,
        conversation__is_removed=False,
        conversation__workflow__in=[WORKFLOW, ASSISTANT_WORKFLOW],
    )
    if execution.status in (
        AgentExecution.Status.PENDING,
        AgentExecution.Status.RUNNING,
    ):
        raise InvalidCardError
    return execution


def _outcomes(choices, expected_ids):
    """What each ticked or unticked record means for the reviewed account."""
    linked = set(expected_ids)
    outcomes = {}
    for identifier, selected in choices.items():
        if identifier in linked:
            outcomes[identifier] = "kept" if selected else "removed"
        else:
            outcomes[identifier] = "linked" if selected else "skipped"
    return outcomes


def _receipt(user, decision):
    authors = (
        ResearcherProfile.objects.filter(user=user)
        .values_list("authors", flat=True)
        .first()
    )
    return {"authors": authors or [], "outcomes": decision.outcomes}


class OpenAlexDecisionService:
    def __init__(self, profiles=None):
        self.profiles = profiles or ResearcherProfileService()

    def confirm(self, user, execution_id, *, intent, choices, expected_ids):
        execution = _finished_execution(user, execution_id)
        card = {"execution": execution, "intent": intent}
        previous = OpenAlexCardDecision.objects.filter(**card).first()
        if previous:
            return _receipt(user, previous)

        # Only the completed, owner-scoped tool calls can define a card.
        if not choices or set(choices) != _offered_ids(execution, intent):
            raise InvalidCardError

        outcomes = _outcomes(choices, expected_ids)
        additions = [i for i, result in outcomes.items() if result == "linked"]
        removals = [i for i, result in outcomes.items() if result == "removed"]
        # A mixed edit must not contact OpenAlex for a stale re-link. The
        # profile service checks again under lock after external requests.
        if (
            removals
            and additions
            and ResearcherProfile.selected_author_ids(user.pk) != expected_ids
        ):
            raise SelectionConflictError
        # OpenAlex requests finish before taking any database locks.
        authors = self.profiles.fetch_authors(additions)
        with transaction.atomic():
            # The unique key also handles competing tabs and lost responses.
            decision, created = OpenAlexCardDecision.objects.get_or_create(
                **card, defaults={"outcomes": outcomes}
            )
            if not created:
                return _receipt(user, decision)
            saved = self.profiles.apply_resolved(
                user,
                authors,
                append=True,
                remove_ids=removals,
                expected_ids=expected_ids if removals or not additions else None,
            )
            return {"authors": saved, "outcomes": decision.outcomes}
