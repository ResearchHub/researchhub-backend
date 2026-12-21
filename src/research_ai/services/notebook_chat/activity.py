"""User-safe activity feed for notebook chat turns.

A curated projection of :func:`conversation_activity_events` into fixed public
shapes. Tool calls carry tool, label, status and timestamps, plus the
enrichments the frontend renders: the note version an edit produced, so an open
editor knows to reload, the id and title of a note the turn created so the
client can link to it, the recruiting list version a ``set_list`` or
``set_filters`` call left so the table beside the chat knows to refetch (a
``set_filters`` call's detail is the filters in force, in one line), a human
detail line (the search
query, author, or attached file), and title/url ``sources`` for citations.
Sources come from every tool that yields citable items -- web search and the
scholarly tools alike -- in one shape, so the frontend renders one citation
list. Narration events carry the prose the model wrote between tool calls,
which is what turns a slow turn from a spinner into a readable account of what
the agent is doing.
Thinking events carry readable reasoning text while dropping provider
signatures and encrypted state.

Whole tool argument and result payloads never pass through. Code execution
adds an explicitly selected, bounded code/stdout preview; provider error text,
encrypted state, note documents, paper full texts, and attached-file text stay
private.

Alongside the feed, :func:`execution_phase` reduces the same events to a single
coarse "what is it doing right now" for a live turn, so a client has something
to show without interpreting the event list itself.
"""

from collections.abc import Iterable

from research_ai.services.agent_persistence.activity import (
    ActivityEvent,
    NarrationEvent,
    ThinkingEvent,
    ToolCallEvent,
)
from research_ai.services.citation_tools import SEARCH_WORKS, VERIFY_CITATIONS
from research_ai.services.note_tools import (
    CREATE_NOTE,
    EDIT_NOTE,
    READ_NOTE,
    RENAME_NOTE,
)
from research_ai.services.notebook_chat.attachment_tools import (
    READ_ATTACHMENT,
    SEARCH_ATTACHMENT,
    VIEW_ATTACHMENT_PAGES,
)
from research_ai.services.notebook_chat.code_execution import (
    CODE_EXECUTION_TOOLS,
    public_code_execution,
)
from research_ai.services.notebook_chat.cover_image_tools import CoverImageToolset
from research_ai.services.notebook_chat.grant_tools import (
    GET_GRANT_DETAILS,
    READ_SELECTED_RFP,
    SEARCH_GRANTS,
    SET_SELECTED_RFP,
)
from research_ai.services.notebook_chat.people_search_tools import FIND_PEOPLE
from research_ai.services.notebook_chat.proposal_details_tools import (
    READ_PROPOSAL_DETAILS,
)
from research_ai.services.notebook_chat.researcher_profile_tools import (
    GET_RESEARCHER_PROFILE,
    PROPOSE_OPENALEX_REMOVAL,
    SUGGEST_OPENALEX_RECORDS,
)
from research_ai.services.notebook_chat.rfp_details_tools import (
    READ_RFP_DETAILS,
    UPDATE_RFP_DETAILS,
)
from research_ai.services.notebook_chat.web_fetch_tools import WEB_FETCH
from research_ai.services.recruiting_chat.filter_tools import SET_FILTERS
from research_ai.services.recruiting_chat.list_tools import READ_LIST, SET_LIST
from research_ai.services.researcher_profile.openalex_tools import (
    GET_WORK_ABSTRACT,
    GET_WORK_FULLTEXT,
    SEARCH_WORK_FULLTEXT,
)
from research_ai.services.user_profile_tools import (
    GET_GOOGLE_SCHOLAR_PROFILE,
    GET_ORCID_RECORD,
    GET_USER_PROFILE,
)

WEB_SEARCH = "web_search"
SEARCH_INSTITUTIONS = "search_institutions"
SEARCH_AUTHORS = "search_authors"
GET_AUTHOR = "get_author"
GET_AUTHOR_WORKS = "get_author_works"

_LABELS = {
    **dict.fromkeys(CODE_EXECUTION_TOOLS, "Code finished"),
    CREATE_NOTE: "Created a note",
    READ_NOTE: "Read the note",
    EDIT_NOTE: "Edited the note",
    RENAME_NOTE: "Renamed the note",
    WEB_SEARCH: "Searched the web",
    WEB_FETCH: "Read a web page",
    SEARCH_GRANTS: "Searched grants",
    GET_GRANT_DETAILS: "Read grant details",
    READ_SELECTED_RFP: "Read the selected RFP",
    SET_SELECTED_RFP: "Selected an RFP",
    READ_PROPOSAL_DETAILS: "Read the proposal details",
    READ_RFP_DETAILS: "Read the RFP details",
    UPDATE_RFP_DETAILS: "Updated the RFP details",
    CoverImageToolset.SET_COVER_LOGO: "Set the cover logo",
    CoverImageToolset.GENERATE_COVER_IMAGE: "Generated a cover",
    SEARCH_WORKS: "Searched the literature",
    VERIFY_CITATIONS: "Checked citations",
    SEARCH_INSTITUTIONS: "Searched institutions",
    SEARCH_AUTHORS: "Searched scholarly authors",
    GET_AUTHOR: "Looked up an author",
    GET_AUTHOR_WORKS: "Fetched an author's publications",
    FIND_PEOPLE: "Searched for people",
    SET_LIST: "Updated the list",
    READ_LIST: "Read the list",
    SET_FILTERS: "Set filters",
    GET_WORK_FULLTEXT: "Read a paper",
    GET_WORK_ABSTRACT: "Read a paper abstract",
    SEARCH_WORK_FULLTEXT: "Searched a paper",
    GET_RESEARCHER_PROFILE: "Read your researcher profile",
    SUGGEST_OPENALEX_RECORDS: "Suggested OpenAlex records",
    PROPOSE_OPENALEX_REMOVAL: "Proposed removing OpenAlex records",
    GET_USER_PROFILE: "Read your profile",
    GET_ORCID_RECORD: "Read your ORCID record",
    GET_GOOGLE_SCHOLAR_PROFILE: "Read your Google Scholar profile",
    READ_ATTACHMENT: "Read an attached file",
    SEARCH_ATTACHMENT: "Searched attached files",
    VIEW_ATTACHMENT_PAGES: "Looked at pages of an attached file",
}
# What each tool is doing while the call is still open, for the live phase.
# Distinct from _LABELS, which reads as a completed step.
_ACTIVE_LABELS = {
    **dict.fromkeys(CODE_EXECUTION_TOOLS, "Running code"),
    CREATE_NOTE: "Creating a note",
    READ_NOTE: "Reading the note",
    EDIT_NOTE: "Editing the note",
    RENAME_NOTE: "Renaming the note",
    WEB_SEARCH: "Searching the web",
    WEB_FETCH: "Reading a web page",
    SEARCH_GRANTS: "Searching grants",
    GET_GRANT_DETAILS: "Reading grant details",
    READ_SELECTED_RFP: "Reading the selected RFP",
    SET_SELECTED_RFP: "Selecting an RFP",
    READ_PROPOSAL_DETAILS: "Reading the proposal details",
    READ_RFP_DETAILS: "Reading the RFP details",
    UPDATE_RFP_DETAILS: "Updating the RFP details",
    CoverImageToolset.SET_COVER_LOGO: "Setting the cover logo",
    CoverImageToolset.GENERATE_COVER_IMAGE: "Generating a cover",
    SEARCH_WORKS: "Searching the literature",
    VERIFY_CITATIONS: "Checking citations",
    SEARCH_INSTITUTIONS: "Searching institutions",
    SEARCH_AUTHORS: "Searching scholarly authors",
    GET_AUTHOR: "Looking up an author",
    GET_AUTHOR_WORKS: "Fetching an author's publications",
    FIND_PEOPLE: "Searching for people",
    SET_LIST: "Updating the list",
    READ_LIST: "Reading the list",
    SET_FILTERS: "Setting filters",
    GET_WORK_FULLTEXT: "Reading a paper",
    GET_WORK_ABSTRACT: "Reading a paper abstract",
    SEARCH_WORK_FULLTEXT: "Searching a paper",
    GET_RESEARCHER_PROFILE: "Reading your researcher profile",
    SUGGEST_OPENALEX_RECORDS: "Looking up OpenAlex records",
    PROPOSE_OPENALEX_REMOVAL: "Checking your OpenAlex records",
    GET_USER_PROFILE: "Reading your profile",
    GET_ORCID_RECORD: "Reading your ORCID record",
    GET_GOOGLE_SCHOLAR_PROFILE: "Reading your Google Scholar profile",
    READ_ATTACHMENT: "Reading an attached file",
    SEARCH_ATTACHMENT: "Searching attached files",
    VIEW_ATTACHMENT_PAGES: "Looking at pages of an attached file",
}
# What the model is doing while it is still writing a tool call's arguments.
# Only tools whose arguments are substantial work in themselves need copy
# distinct from the active label: an edit is drafted for seconds before the
# call runs, whereas a search query is written in an instant.
_DRAFTING_LABELS = {
    **dict.fromkeys(CODE_EXECUTION_TOOLS, "Preparing code"),
    EDIT_NOTE: "Drafting an edit",
}
# The input field per tool whose value is the user's own kind of text -- safe
# and meaningful to echo as the event detail.
_DETAIL_INPUT_FIELDS = {
    WEB_SEARCH: "query",
    WEB_FETCH: "url",
    SEARCH_GRANTS: "query",
    SEARCH_WORKS: "title",
    SEARCH_INSTITUTIONS: "query",
    SEARCH_AUTHORS: "name",
    FIND_PEOPLE: "description",
    SEARCH_WORK_FULLTEXT: "query",
    SEARCH_ATTACHMENT: "query",
}
# Tools whose event detail is a name only their result carries.
_DETAIL_RESULT_FIELDS = {
    GET_AUTHOR: "display_name",
    READ_ATTACHMENT: "filename",
    VIEW_ATTACHMENT_PAGES: "filename",
    SET_FILTERS: "summary",
}
_MAX_DETAIL_CHARS = 200
_MAX_SOURCES = 5
# Narration between tool calls is a sentence or two in practice. The bound is
# generous enough never to cut real narration, and only exists so one
# pathological turn cannot make every poll of this conversation huge.
_MAX_NARRATION_CHARS = 4000
_MAX_THINKING_CHARS = 4000

PHASE_QUEUED = "queued"
PHASE_USING_TOOL = "using_tool"
PHASE_RESPONDING = "responding"
PHASE_THINKING = "thinking"


def public_activity(
    events: Iterable[ActivityEvent],
    *,
    execution_active: bool,
    answer_published: bool,
    published_answer: str | None,
) -> list[dict]:
    """Render events to the public shapes; nothing raw passes through."""
    public = []
    for event in events:
        if isinstance(event, NarrationEvent):
            rendered = _public_narration(event, answer_published, published_answer)
        elif isinstance(event, ThinkingEvent):
            rendered = _public_thinking(event)
        elif isinstance(event, ToolCallEvent):
            rendered = _public_tool_call(event, execution_active)
        else:
            rendered = None
        if rendered is not None:
            public.append(rendered)
    return public


def execution_phase(
    events: Iterable[ActivityEvent],
    *,
    execution_active: bool,
    execution_claimed: bool,
) -> dict | None:
    """What a live turn is doing right now, or ``None`` once it is terminal.

    A turn no worker has claimed yet is ``queued``: nothing is thinking, and
    during a backlog that difference stays visible for a while. Everything
    else is derived rather than stored: the trace rows already say it, and a
    separate persisted phase would be one more thing a dead worker could leave
    lying about the run's state.
    """
    if not execution_active:
        return None
    if not execution_claimed:
        return {"state": PHASE_QUEUED, "label": "Waiting to start"}
    ordered = list(events)
    # Stale open calls -- ones a later assistant row has overtaken -- are
    # history whose receipt was lost, not what the turn is doing now.
    open_calls = [
        event
        for event in ordered
        if isinstance(event, ToolCallEvent) and not event.completed and not event.stale
    ]
    if len(open_calls) == 1:
        (call,) = open_calls
        return {
            "state": PHASE_USING_TOOL,
            "label": _active_label(call.tool),
            "tool": call.tool,
        }
    if open_calls:
        # One turn can dispatch several calls. They run in their emitted order
        # but their results land as one batch, so mid-batch the trace cannot
        # say which call is the current one -- naming any would be a guess.
        return {"state": PHASE_USING_TOOL, "label": "Running tools"}
    if ordered and isinstance(ordered[-1], NarrationEvent):
        return {"state": PHASE_RESPONDING, "label": "Writing a response"}
    return {"state": PHASE_THINKING, "label": "Thinking"}


def _public_narration(
    event: NarrationEvent, answer_published: bool, published_answer: str | None
) -> dict | None:
    # Once the final assistant text is published as the chat message, echoing
    # it here too would show the answer twice. Until then it stays: on a live
    # turn nothing is published yet, and a turn that fails or is stopped never
    # publishes, leaving the feed as the only account of what the model last
    # said.
    # The containment clause keeps the flag honest: trace writes are
    # best-effort, so ``from_final_turn`` can land on the newest *surviving*
    # row rather than the answer's own. Text the published answer does not
    # contain is narration a lost final write left behind, and it stays. The
    # answer joins its row's text blocks verbatim, so containment holds for
    # every block that really is the answer. With no published text to check
    # -- a regeneration replaced this answer -- position stands, keeping the
    # replaced answer buried.
    if (
        event.from_final_turn
        and answer_published
        and (published_answer is None or event.text in published_answer)
    ):
        return None
    return {
        "type": "narration",
        "text": event.text[:_MAX_NARRATION_CHARS],
        "at": event.at,
    }


def _public_thinking(event: ThinkingEvent) -> dict:
    return {
        "type": "thinking",
        "text": event.text[:_MAX_THINKING_CHARS],
        "at": event.at,
    }


def _public_tool_call(event: ToolCallEvent, execution_active: bool) -> dict:
    public = {
        "type": "tool_call",
        "tool": event.tool,
        "label": _label(event.tool),
        "status": _status(event, execution_active),
        "started_at": event.started_at,
        "finished_at": event.finished_at,
    }
    detail = _detail(event)
    if detail:
        public["detail"] = detail
    if event.server_side and event.tool in CODE_EXECUTION_TOOLS:
        status = public["status"]
        public["label"] = {
            "in_progress": "Running code",
            "succeeded": "Code finished",
            "failed": "Code execution failed",
            "interrupted": "Code execution interrupted",
        }[status]
        details, summary = public_code_execution(event)
        if details:
            public["code_execution"] = details
        if summary:
            public["detail"] = summary
    succeeded = event.completed and not event.is_error
    if succeeded and event.tool == EDIT_NOTE:
        version_id = (event.result or {}).get("version_id")
        if isinstance(version_id, int):
            public["note_version_id"] = version_id
    if succeeded and event.tool == CREATE_NOTE:
        result = event.result or {}
        note_id = result.get("note_id")
        if isinstance(note_id, int):
            public["note_id"] = note_id
            public["note_title"] = str(result.get("title") or "")
    if succeeded and event.tool == SUGGEST_OPENALEX_RECORDS:
        # The app shows these with a button; only that click links them.
        records = (event.result or {}).get("records")
        if isinstance(records, list) and records:
            public["openalex_records"] = records
    if succeeded and event.tool == PROPOSE_OPENALEX_REMOVAL:
        # Shown with a remove button; only that click removes them.
        records = (event.result or {}).get("records")
        if isinstance(records, list) and records:
            public["openalex_removals"] = records
    if succeeded and event.tool in (SET_LIST, SET_FILTERS):
        # Tells a client its copy of the recruiting list is stale.
        version = (event.result or {}).get("version")
        if isinstance(version, int) and not isinstance(version, bool):
            public["list_version"] = version
    if succeeded:
        sources = _sources(event)
        if sources:
            public["sources"] = sources
    return public


def _label(tool: str) -> str:
    if tool in _LABELS:
        return _LABELS[tool]
    return f"Used {tool}" if tool else "Ran a tool"


def _active_label(tool: str) -> str:
    if tool in _ACTIVE_LABELS:
        return _ACTIVE_LABELS[tool]
    return f"Running {tool}" if tool else "Running a tool"


def drafting_label(tool: str) -> str:
    """Live copy for a tool call the model is composing but has not sent."""
    if tool in _DRAFTING_LABELS:
        return _DRAFTING_LABELS[tool]
    if tool in _ACTIVE_LABELS:
        return _ACTIVE_LABELS[tool]
    return f"Preparing {tool}" if tool else "Preparing a tool call"


def _status(event: ToolCallEvent, execution_active: bool) -> str:
    if not event.completed:
        return "in_progress" if execution_active else "interrupted"
    return "failed" if event.is_error else "succeeded"


def _detail(event: ToolCallEvent) -> str | None:
    field = _DETAIL_INPUT_FIELDS.get(event.tool)
    if field is not None:
        value = event.input.get(field)
    elif event.tool in _DETAIL_RESULT_FIELDS and event.completed and not event.is_error:
        # The input is an opaque id (an OpenAlex author, an attachment); the
        # human-meaningful name only exists in the result.
        value = (event.result or {}).get(_DETAIL_RESULT_FIELDS[event.tool])
    else:
        return None
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()[:_MAX_DETAIL_CHARS]


def _sources(event: ToolCallEvent) -> list[dict]:
    """Title/url pairs from any tool whose result carries citable items.

    Web search returns ``{"results": [...]}`` locally and ``{"content":
    [...]}`` when the provider ran it; scholarly works live under ``works``
    (``results`` for search_works) with their url in ``source_url``; a
    full-text read echoes the one paper it read. All reduce to the same
    citation shape, and anything unrecognized reduces to nothing.
    """
    result = event.result or {}
    if event.tool == WEB_SEARCH:
        items = result.get("content") if event.server_side else result.get("results")
        url_field = "url"
    elif event.tool == SEARCH_GRANTS:
        items = result.get("grants")
        url_field = "url"
    elif event.tool in (WEB_FETCH, GET_GRANT_DETAILS, READ_SELECTED_RFP):
        items = [result]
        url_field = "url"
    elif event.tool == SET_SELECTED_RFP:
        items = [result.get("selected_rfp")]
        url_field = "url"
    elif event.tool == GET_AUTHOR_WORKS:
        items = result.get("works")
        url_field = "source_url"
    elif event.tool == SEARCH_WORKS:
        items = result.get("results")
        url_field = "source_url"
    elif event.tool in (GET_WORK_ABSTRACT, GET_WORK_FULLTEXT, SEARCH_WORK_FULLTEXT):
        items = [result]
        url_field = "source_url"
    else:
        return []
    return _citations(items, url_field)


def _citations(items, url_field: str) -> list[dict]:
    """Reduce result items to at most ``_MAX_SOURCES`` title/url pairs."""
    if not isinstance(items, list):
        return []
    citations = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url = str(item.get(url_field) or "").strip()
        if not url:
            continue
        citations.append({"title": str(item.get("title") or "").strip(), "url": url})
        if len(citations) >= _MAX_SOURCES:
            break
    return citations
