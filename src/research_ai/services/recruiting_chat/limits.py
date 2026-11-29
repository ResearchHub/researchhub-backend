"""What a free ResearchHub Recruiting account may do, and the counts behind it.

A free account (not ``RecruitingPassService.is_extended``) gets:

- ``FREE_SEARCHES`` searches for the life of the account. A search is a
  recruiting chat that has received its brief (any recruiter message);
  deleted chats and chats made while extended count, empty chats do not.
- ``FREE_FOLLOWUPS`` messages after the brief in each search.
- The top ``FREE_VISIBLE_PEOPLE`` people of each list, less one per person
  removed by hand, unless the list is full access (``RecruitingList``).

The rules are applied by ``access_service``; this module holds the numbers,
the refusal codes and the queries, and imports no other recruiting service.
"""

from research_ai.models import AgentConversation, AgentConversationMessage

# The recruiting chat workflow's name (``workflow`` re-exports it).
RECRUITING_WORKFLOW = "recruiting_chat"

FREE_SEARCHES = 2
FREE_FOLLOWUPS = 3
FREE_VISIBLE_PEOPLE = 5

SEARCH_LIMIT_CODE = "recruiting_search_limit"
FOLLOWUP_LIMIT_CODE = "recruiting_followup_limit"
PASS_ENDED_CODE = "recruiting_pass_ended"
FILTERS_LOCKED_CODE = "recruiting_filters_locked"

# ``access.reason`` values in the chat representation.
REASON_SEARCH_LIMIT = "search_limit"
REASON_FOLLOWUP_LIMIT = "followup_limit"
REASON_PASS_ENDED = "pass_ended"

DETAILS = {
    SEARCH_LIMIT_CODE: (
        "You have used your free searches. The ResearchHub Recruiting pass "
        "gives you unlimited searches."
    ),
    FOLLOWUP_LIMIT_CODE: (
        "This free search has used its follow-up messages. The ResearchHub "
        "Recruiting pass lets you keep refining it."
    ),
    PASS_ENDED_CODE: (
        "Your ResearchHub Recruiting pass has ended. The list stays yours to "
        "view and export; renew the pass to keep working on it."
    ),
}


class RecruitingLimitError(PermissionError):
    """A free account's limit refused the request; ``code`` says which."""

    def __init__(self, code: str):
        super().__init__(DETAILS[code])
        self.code = code
        self.detail = DETAILS[code]


def recruiter_messages(conversation: AgentConversation) -> int:
    """How many messages the recruiter has sent in ``conversation``.

    Every user message counts. The ``Filters changed`` lines a filter change
    writes are user messages too, but only extended accounts can make them,
    and that makes the list full access, where this count is not used.
    """
    return AgentConversationMessage.objects.filter(
        conversation=conversation, role=AgentConversationMessage.Role.USER
    ).count()


def searches_made(user, workflow: str) -> int:
    """Recruiting chats ``user`` ever sent a brief in, deleted ones included."""
    return (
        AgentConversation.objects.filter(
            user=user,
            workflow=workflow,
            chat_messages__role=AgentConversationMessage.Role.USER,
        )
        .distinct()
        .count()
    )
