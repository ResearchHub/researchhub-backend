"""The recruiting agent's ``set_filters`` tool.

The agent sets a filter only for a hard requirement the recruiter states, in
the first brief or a later message. Only the keys given change, and they are
marked as read from the brief (``filters_from_brief``). The change takes
effect at once: whoever now fails is hidden, and every later ``find_people``
call in the turn applies it. Nobody comes back by it: the result names the
hidden people who pass again, and the agent decides. Region shortcuts ("EU",
"Europe", "Nordics") are expanded to country codes here; the saved filters
hold codes only. The call shows in the chat's activity feed with the filters
in one line (``summary``) and the list version it left.
"""

import logging
from collections.abc import Callable

from research_ai.models import AgentConversation
from research_ai.services.agent import Tool
from research_ai.services.recruiting_chat.countries import REGIONS
from research_ai.services.recruiting_chat.filters import (
    EXPERIENCE_RANGES,
    MAX_INSTITUTIONS,
    PUBLISHED_WITHIN,
    SECTORS,
    FiltersError,
    validate_filters,
)
from research_ai.services.recruiting_chat.limits import FILTERS_LOCKED_CODE
from research_ai.services.recruiting_chat.list_service import (
    RecruitingListService,
    fit_result,
)
from research_ai.services.recruiting_chat.list_tools import free_account_note

logger = logging.getLogger(__name__)

SET_FILTERS = "set_filters"

_INSTITUTIONS = {
    "type": "array",
    "maxItems": MAX_INSTITUTIONS,
    "items": {
        "type": "object",
        "properties": {
            "id": {
                "type": "string",
                "description": "OpenAlex institution id, e.g. I136199984, from "
                "search_institutions.",
            },
            "name": {"type": "string", "description": "Its display name."},
        },
        "required": ["id", "name"],
    },
}

_SCHEMA = {
    "type": "object",
    "properties": {
        "countries": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Where the person must work now: ISO 3166-1 alpha-2 codes "
                "(DE, US) or region shortcuts, which the server expands to "
                f"countries: {', '.join(sorted(REGIONS))}. An empty list "
                "clears the filter."
            ),
        },
        "sectors": {
            "type": "array",
            "items": {"enum": list(SECTORS)},
            "description": (
                "Sector of a current institution: industry (companies), "
                "academia (universities, hospitals, research facilities, "
                "government labs, nonprofits) or other."
            ),
        },
        "institutions_include": {
            **_INSTITUTIONS,
            "description": "Only people now at one of these (subsidiaries included).",
        },
        "institutions_exclude": {
            **_INSTITUTIONS,
            "description": "Leave out people now at any of these "
            "(subsidiaries included).",
        },
        "published_within_years": {
            "type": ["integer", "null"],
            "enum": [*PUBLISHED_WITHIN, None],
            "description": "A paper of any kind within this many years; null "
            "clears it.",
        },
        "experience": {
            "type": "array",
            "items": {"enum": list(EXPERIENCE_RANGES)},
            "description": "Years since the person's first paper, in any of "
            "these ranges.",
        },
    },
}


class RecruitingFilterToolset:
    """``set_filters`` for one recruiting chat."""

    def __init__(
        self,
        *,
        conversation: AgentConversation,
        list_service: RecruitingListService | None = None,
        allowed: Callable[[], bool] | None = None,
        shown_limit: Callable[[], int | None] | None = None,
    ):
        """``allowed`` says whether filters may be set now (a free account
        may only during a chat's first turn); ``None`` always allows.
        ``shown_limit`` is as for the list tools."""
        self._conversation = conversation
        self._lists = RecruitingListService() if list_service is None else list_service
        self._allowed = allowed
        self._shown_limit = shown_limit

    def build_tools(self) -> list[Tool]:
        return [
            Tool(
                name=SET_FILTERS,
                description=(
                    "Set the search's filters, only for hard requirements the "
                    'recruiter stated ("must be in Germany", "industry '
                    'only"), never for preferences or your own guesses. '
                    "Give only the filters to change; the others stay. They "
                    "take effect at once: people on the list who fail are "
                    "taken off it, and find_people applies them from now on, "
                    "so search again afterwards to refill the list. Location, "
                    "sector and institutions test where a person works now. "
                    "Never loosen or clear a filter unless the recruiter asks. "
                    "Returns the filters in force, a one-line summary, who "
                    "was taken off (hidden), and passing_again: people taken "
                    "off earlier who pass now, with the reasons they had. "
                    "They are not put back by themselves; list those who "
                    "still fit with set_list, by id and without a reason."
                ),
                input_schema=_SCHEMA,
                handler=self._set_filters,
            )
        ]

    def _set_filters(self, args: dict) -> dict:
        args = args or {}
        if self._allowed is not None and not self._allowed():
            return {
                "error": (
                    "Filters can be changed after the first message only with "
                    "the Scientist Finder pass. Tell the recruiter that "
                    "changing filters comes with the pass; the filters in "
                    "force stay as they are."
                ),
                "code": FILTERS_LOCKED_CODE,
            }
        if not args:
            return {"error": "Give at least one filter to set."}
        try:
            values = validate_filters(args, partial=True, regions=True)
        except FiltersError as error:
            return {"error": "Some filters are not valid.", "errors": error.errors}
        try:
            change = self._lists.apply_brief_filters(self._conversation, values)
            summary = self._lists.summary(self._conversation)
            limit = self._shown_limit() if self._shown_limit is not None else None
        except Exception:  # noqa: BLE001  # handlers report, never raise
            logger.exception(
                "set_filters failed (conversation=%s)", self._conversation.id
            )
            return {"error": "The filters could not be saved; try again."}
        result = {
            "summary": change["summary"],
            "filters": change["filters"],
            "hidden": change["hidden"],
            "passing_again": change["passing_again"],
            "version": summary["version"],
            "count": summary["count"],
        }
        fit_result(result)
        if limit is not None:
            result.setdefault("notes", []).append(free_account_note(limit))
        return result
