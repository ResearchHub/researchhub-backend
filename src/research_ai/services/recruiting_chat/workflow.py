"""The recruiting chat's turn setup on the notebook chat engine.

A recruiting turn gets its own system prompt, its own message screen, and a
toolset of people search, the list tools, ``set_filters``, OpenAlex author
and work lookups,
``search_works``, the attachment tools, and ``web_fetch`` for a link the user
pasted, plus ``find_emails`` when the acting user is extended (has a pass, or
is on the invited or privileged tier otherwise). It gets no note, grant, RFP,
cover image or profile tools, and no open web search (``native_tools`` is
empty, and no local ``web_search`` is added; email lookups search inside their
own tool).

``find_people`` reads the search's saved filters at every call (never the
model's word for them), so a ``set_filters`` call or a recruiter's change
applies to the next search, and records each person's filter values. The
searches of the latest turn that made any are kept for the job that refills
the list after a filter change (``refill_service``).
"""

from collections.abc import Callable
from functools import cached_property

from research_ai.prompts.recruiting_chat_prompts import (
    build_recruiting_chat_system_prompt,
)
from research_ai.services.agent import Toolset
from research_ai.services.citation_tools import SEARCH_WORKS, CitationToolset
from research_ai.services.message_screening import MessageScreeningService
from research_ai.services.notebook_chat.people_search_tools import (
    PeopleSearchToolset,
)
from research_ai.services.notebook_chat.workflows import WorkflowTurn
from research_ai.services.recruiting_chat.access_service import (
    RecruitingAccessService,
)
from research_ai.services.recruiting_chat.contact_service import (
    RecruitingContactService,
)
from research_ai.services.recruiting_chat.contact_tools import (
    RecruitingContactToolset,
)
from research_ai.services.recruiting_chat.filter_tools import RecruitingFilterToolset
from research_ai.services.recruiting_chat.filters import changed_line
from research_ai.services.recruiting_chat.list_service import RecruitingListService
from research_ai.services.recruiting_chat.list_tools import RecruitingListToolset
from research_ai.services.recruiting_chat.pass_service import RecruitingPassService
from research_ai.services.researcher_profile.openalex_tools import (
    SUBMIT_PROFILE,
    OpenAlexToolset,
)

# Author record fields a list row needs beyond find_people's own: the filters'
# and the past institutions.
PERSON_AUTHOR_FIELDS = ("counts_by_year", "affiliations")

# One question, stored in the ``off_purpose`` column; ``promotional`` stays
# null. Same mechanics as the assistant's screen: reject at the shared
# threshold, let a message through when the screen is down.
SCREENING_QUESTIONS = {
    "off_purpose": {
        "type": "noul",
        "instructions": (
            "Scientist Finder helps recruiters find researchers to hire: "
            "the user describes a role or the expertise wanted, pastes or "
            "attaches a job description or a link to one, and refines a "
            "ranked list of researchers. Judging the latest message together "
            "with the earlier messages and the attached files: is the user "
            "using it for something other than finding researchers, such as "
            "general chat, marketing copy, essays or articles, or coding help?"
        ),
        "criteria": {
            "true": (
                "The request has nothing to do with finding or assessing "
                "researchers: general chat, marketing or promotional copy, "
                "essays, articles or homework, coding help, or other "
                "unrelated work."
            ),
            "false": (
                "The request is about finding researchers: describing a role, "
                "expertise or the people wanted; a job description or a link "
                "to one; refining, filtering or questioning the list; asking "
                "about a person or their papers; asking for contact details; "
                "or anything commercial about hiring, even if short or vague."
            ),
        },
    },
}


def compose_recruiting_toolset(
    *,
    people_search_toolset,
    list_toolset,
    filter_toolset,
    openalex_toolset,
    citation_toolset,
    attachment_toolset,
    web_fetch_toolset,
    contact_toolset=None,
    native_tool_names: frozenset[str] = frozenset(),
) -> Toolset:
    """People search + the list + filters (+ email lookup) + OpenAlex lookups
    + files and pasted links. ``contact_toolset`` is given for extended users
    only."""
    candidates = list(people_search_toolset.build_tools())
    candidates.extend(list_toolset.build_tools())
    candidates.extend(filter_toolset.build_tools())
    if contact_toolset is not None:
        candidates.extend(contact_toolset.build_tools())
    candidates.extend(
        tool for tool in openalex_toolset.build_tools() if tool.name != SUBMIT_PROFILE
    )
    candidates.extend(
        tool for tool in citation_toolset.build_tools() if tool.name == SEARCH_WORKS
    )
    candidates.extend(attachment_toolset.build_tools())
    candidates.extend(web_fetch_toolset.build_tools())
    return Toolset([tool for tool in candidates if tool.name not in native_tool_names])


class RecruitingWorkflow:
    """``ChatWorkflow`` for recruiting chats.

    Every collaborator is injectable for tests. ``people_search_toolset_factory``
    is called with ``oa_client``, ``people_sink``, ``people_filter``,
    ``author_fields``, ``report_pool_size`` (off) and ``search_sink``; the
    people sink records each search's people so ``set_list`` can accept them
    in any later turn, the search sink keeps the turn's searches, and
    ``people_filter`` returns the search's saved filters at each call.
    ``pass_service`` decides who is extended; ``contact_service`` runs their
    email lookups; ``access_service`` applies the free-account limits: the
    list tools say how much of the list the recruiter sees, ``set_filters``
    works for a free account in a chat's first turn only, and the model's
    reasoning is kept out of the stream preview while the owner sees only
    part of the list (``hides_thinking``). ``turn_notice`` tells the model of
    filter changes it has not seen.
    """

    native_tools = frozenset()

    def __init__(
        self,
        *,
        screening_service: MessageScreeningService | None = None,
        list_service: RecruitingListService | None = None,
        people_search_toolset_factory: Callable[..., PeopleSearchToolset] | None = None,
        pass_service: RecruitingPassService | None = None,
        contact_service: RecruitingContactService | None = None,
        access_service: RecruitingAccessService | None = None,
    ):
        self._screening = screening_service
        self.lists = RecruitingListService() if list_service is None else list_service
        self.passes = RecruitingPassService() if pass_service is None else pass_service
        self.access = (
            RecruitingAccessService(pass_service=self.passes)
            if access_service is None
            else access_service
        )
        self._contact_service = contact_service
        self._people_search_toolset_factory = (
            PeopleSearchToolset
            if people_search_toolset_factory is None
            else people_search_toolset_factory
        )

    @cached_property
    def screening(self) -> MessageScreeningService:
        # Built on first use: the engine looks the workflow up on every turn.
        if self._screening is not None:
            return self._screening
        return MessageScreeningService(questions=SCREENING_QUESTIONS)

    def hides_thinking(self, conversation) -> bool:
        """Whether the turn's reasoning stays out of the browser: while the
        owner sees only part of the list, it would name people they may not
        see."""
        return not self.access.visibility(conversation).full_access

    def turn_notice(self, conversation, trigger) -> str | None:
        """What the turn's prompt opens with: the recruiter's filter changes
        since the agent last revised the list. ``None`` when there are none,
        or when the message is the line that reports them."""
        if trigger.content == changed_line(self.lists.filters(conversation)):
            return None
        return self.lists.change_notice(conversation)

    def system_prompt(self) -> str:
        return build_recruiting_chat_system_prompt()

    def build_toolset(self, turn: WorkflowTurn) -> Toolset:
        conversation = turn.conversation
        searches: list[dict] = []  # this turn's, so far

        def keep_search(search: dict) -> None:
            searches.append(search)
            self.lists.save_searches(conversation, searches)

        contact_toolset = None
        # Decided per turn, from the tier as it is now: a pass bought or
        # lapsed between turns shows up in the next one.
        if self.passes.is_extended(conversation.user):
            contact_toolset = RecruitingContactToolset(
                conversation=conversation,
                contact_service=self._contact_service
                or RecruitingContactService(list_service=self.lists),
            )
        return compose_recruiting_toolset(
            people_search_toolset=self._people_search_toolset_factory(
                oa_client=turn.oa_client,
                people_sink=lambda people: self.lists.record_candidates(
                    conversation, people
                ),
                people_filter=lambda: self.lists.filter_check(conversation),
                author_fields=PERSON_AUTHOR_FIELDS,
                report_pool_size=False,
                search_sink=keep_search,
            ),
            list_toolset=RecruitingListToolset(
                conversation=conversation,
                list_service=self.lists,
                shown_limit=lambda: self.access.visibility(conversation).limit,
            ),
            filter_toolset=RecruitingFilterToolset(
                conversation=conversation,
                list_service=self.lists,
                allowed=lambda: self.access.may_set_filters(conversation),
                shown_limit=lambda: self.access.visibility(conversation).limit,
            ),
            # Closed-access works too, as in the assistant.
            openalex_toolset=OpenAlexToolset(
                client=turn.oa_client, open_access_only_default=False
            ),
            citation_toolset=CitationToolset(oa_client=turn.oa_client),
            attachment_toolset=turn.attachment_toolset,
            web_fetch_toolset=turn.web_fetch_toolset,
            contact_toolset=contact_toolset,
            native_tool_names=turn.native_tool_names,
        )
