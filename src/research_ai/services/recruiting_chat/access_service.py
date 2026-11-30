"""Who may see and do what in a recruiting chat: the free-account limits.

Extended accounts (``RecruitingPassService.is_extended``) see every list in
full and may always send. A free account gets the limits in ``limits``:

- **Visibility.** A list is *full access* once an extended account has viewed
  it or run a turn on it (``RecruitingList.full_access_at``, set by
  ``visibility`` and ``mark_full_access``), so buying a pass reveals every
  list and lists built under a pass stay whole after it ends. On any other
  list a free account sees the top ``FREE_VISIBLE_PEOPLE`` by rank, less one
  per person removed by hand (floor 0), and nothing else: ``Visibility.limit``
  is what every route that sends list data to the browser cuts the list to,
  and people below it are treated as not on the list. The top people are
  counted among those shown: anyone a filter change hid is not on the list
  for any account.
- **Sending.** ``check_send`` runs under the conversation's lock, before a
  turn is created or budget reserved: a full-access chat is locked once the
  pass has ended, a brief needs a search left, and a free search takes
  ``FREE_FOLLOWUPS`` messages after its brief. For a brief it also locks the
  user's row, so two briefs sent at once cannot both take the last search.
- **Filters.** The agent may set filters for a free account during a
  chat's first turn only (``may_set_filters``).

``chat_access`` is the ``access`` object of the chat representation, and
``plan_fields`` the free-search fields of the account's ``plan``.
"""

from dataclasses import dataclass

from django.contrib.auth import get_user_model
from django.utils import timezone

from research_ai.models import (
    AgentConversation,
    RecruitingList,
    RecruitingListEntry,
)
from research_ai.services.recruiting_chat.limits import (
    FOLLOWUP_LIMIT_CODE,
    FREE_FOLLOWUPS,
    FREE_SEARCHES,
    FREE_VISIBLE_PEOPLE,
    PASS_ENDED_CODE,
    REASON_FOLLOWUP_LIMIT,
    REASON_PASS_ENDED,
    REASON_SEARCH_LIMIT,
    RECRUITING_WORKFLOW,
    SEARCH_LIMIT_CODE,
    RecruitingLimitError,
    recruiter_messages,
    searches_made,
)
from research_ai.services.recruiting_chat.pass_service import RecruitingPassService


@dataclass(frozen=True)
class Visibility:
    """How much of a list the chat's owner may see.

    ``limit`` is ``None`` for the whole list, else how many people from the
    top. ``full_access`` says the viewer sees the whole list.
    """

    limit: int | None

    @property
    def full_access(self) -> bool:
        return self.limit is None


FULL = Visibility(limit=None)


class RecruitingAccessService:
    """Visibility, send checks and plan fields; ``pass_service`` is injectable."""

    def __init__(self, *, pass_service: RecruitingPassService | None = None):
        self.passes = RecruitingPassService() if pass_service is None else pass_service

    # -- full access --------------------------------------------------------

    @staticmethod
    def mark_full_access(conversation: AgentConversation, *, create: bool) -> None:
        """Make the chat's list full access; one conditional UPDATE once set.

        ``create`` makes the list row when the chat has none yet (a turn is
        about to build it); a plain view leaves a list-less chat alone.
        """
        now = timezone.now()
        updated = RecruitingList.objects.filter(
            conversation=conversation, full_access_at__isnull=True
        ).update(full_access_at=now)
        if not updated and create:
            RecruitingList.objects.get_or_create(
                conversation=conversation, defaults={"full_access_at": now}
            )

    def visibility(self, conversation: AgentConversation) -> Visibility:
        """What the chat's owner sees of its list; marks it full access for
        an extended owner."""
        if self.passes.is_extended(conversation.user):
            self.mark_full_access(conversation, create=False)
            return FULL
        recruiting_list = (
            RecruitingList.objects.filter(conversation=conversation)
            .only("id", "full_access_at")
            .first()
        )
        if recruiting_list is None:
            return Visibility(limit=FREE_VISIBLE_PEOPLE)
        if recruiting_list.full_access_at is not None:
            return FULL
        removed = RecruitingListEntry.all_objects.filter(
            recruiting_list=recruiting_list, is_removed=True
        ).count()
        return Visibility(limit=max(0, FREE_VISIBLE_PEOPLE - removed))

    @staticmethod
    def is_full_access(conversation: AgentConversation) -> bool:
        return RecruitingList.objects.filter(
            conversation=conversation, full_access_at__isnull=False
        ).exists()

    # -- sending -----------------------------------------------------------

    def check_send(self, conversation: AgentConversation) -> None:
        """Raise ``RecruitingLimitError`` if the owner may not send now.

        Call inside a transaction holding the conversation's row lock. An
        extended owner always may, and their turn makes the list full access.
        """
        user = conversation.user
        if self.passes.is_extended(user):
            self.mark_full_access(conversation, create=True)
            return
        if self.is_full_access(conversation):
            raise RecruitingLimitError(PASS_ENDED_CODE)
        sent = recruiter_messages(conversation)
        if sent == 0:
            # Serializes briefs across the user's chats (the engine's own
            # admission takes the same lock after the conversation's).
            get_user_model()._default_manager.select_for_update().get(pk=user.pk)
            if searches_made(user, RECRUITING_WORKFLOW) >= FREE_SEARCHES:
                raise RecruitingLimitError(SEARCH_LIMIT_CODE)
        elif sent > FREE_FOLLOWUPS:
            raise RecruitingLimitError(FOLLOWUP_LIMIT_CODE)

    def chat_access(self, conversation: AgentConversation) -> dict:
        """The chat representation's ``access`` object."""
        user = conversation.user
        if self.passes.is_extended(user):
            return {"can_send": True, "reason": None, "followups_left": None}
        if self.is_full_access(conversation):
            return {
                "can_send": False,
                "reason": REASON_PASS_ENDED,
                "followups_left": None,
            }
        sent = recruiter_messages(conversation)
        if sent == 0:
            can_send = searches_made(user, RECRUITING_WORKFLOW) < FREE_SEARCHES
            return {
                "can_send": can_send,
                "reason": None if can_send else REASON_SEARCH_LIMIT,
                "followups_left": FREE_FOLLOWUPS,
            }
        left = max(0, FREE_FOLLOWUPS - (sent - 1))
        return {
            "can_send": left > 0,
            "reason": None if left else REASON_FOLLOWUP_LIMIT,
            "followups_left": left,
        }

    # -- filters -------------------------------------------------------------

    def may_set_filters(self, conversation: AgentConversation) -> bool:
        """Whether the agent may set filters now: always for an extended
        owner, during the chat's first turn for a free one."""
        if self.passes.is_extended(conversation.user):
            return True
        return recruiter_messages(conversation) <= 1

    # -- the plan ------------------------------------------------------------

    def plan(self, user) -> dict:
        """The account's ``plan``: the pass's fields and the free searches."""
        plan = self.passes.plan(user)
        return {**plan, **self.plan_fields(user, extended=plan["extended"])}

    def plan_fields(self, user, *, extended: bool | None = None) -> dict:
        """The free-search fields of the account's ``plan``."""
        extended = self.passes.is_extended(user) if extended is None else extended
        left = (
            None
            if extended
            else max(0, FREE_SEARCHES - searches_made(user, RECRUITING_WORKFLOW))
        )
        return {
            "free_searches": FREE_SEARCHES,
            "free_searches_left": left,
            "can_start_search": extended or left > 0,
            "free_visible_people": FREE_VISIBLE_PEOPLE,
            "free_followups": FREE_FOLLOWUPS,
        }
