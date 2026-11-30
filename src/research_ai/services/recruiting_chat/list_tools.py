"""The recruiting agent's list tools: ``set_list`` and ``read_list``.

``set_list`` takes the whole list in order, so one small schema covers
publishing, adding, dropping, reordering and rewording; a person already on
the list keeps their reason when it is left out, so unchanged reasons are not
re-sent. The rules on who may be listed are the list service's (see
``list_service``); refusals come back as ``notes``.

Every ``set_list`` also carries the agent's brief and may say how many people
are wanted. They are saved for the job that refills the list after a filter
change (``refill_service``) and never shown to anyone.
"""

import logging
from collections.abc import Callable

from research_ai.models import AgentConversation
from research_ai.services.agent import Tool
from research_ai.services.recruiting_chat.list_service import (
    DEFAULT_LIST_PEOPLE,
    MAX_BRIEF_CHARS,
    MAX_LIST_PEOPLE,
    MAX_REASON_CHARS,
    RecruitingListService,
)

logger = logging.getLogger(__name__)

SET_LIST = "set_list"
READ_LIST = "read_list"

_SET_LIST_SCHEMA = {
    "type": "object",
    "properties": {
        "people": {
            "type": "array",
            "maxItems": MAX_LIST_PEOPLE,
            "description": (
                "The whole list, best fit first. Anyone on the list now but "
                "missing here is dropped; people in passing_again missing here "
                "just stay off it."
            ),
            "items": {
                "type": "object",
                "properties": {
                    "openalex_id": {
                        "type": "string",
                        "description": "The person's OpenAlex author id from "
                        "find_people or read_list, e.g. A5023888391.",
                    },
                    "reason": {
                        "type": "string",
                        "description": (
                            "One line on why they fit the brief, at most "
                            f"{MAX_REASON_CHARS} characters. Required for a "
                            "new person; leave it out to keep the reason a "
                            "person on the list or in passing_again already "
                            "has. Give one to anyone whose reason is empty."
                        ),
                    },
                },
                "required": ["openalex_id"],
            },
        },
        "brief": {
            "type": "string",
            "maxLength": MAX_BRIEF_CHARS,
            "description": (
                "What the recruiter wants, as it stands now, whole every time: "
                "who fits, who does not, standing instructions (including who "
                "or what to leave out or put first), and how many people are "
                "wanted. The server refills the list from it when the "
                "recruiter changes the filters without you, so it must make "
                "sense without the chat. No personal characteristics (gender, "
                "age, ethnicity, nationality and the like), and not the "
                "filters. Never shown to the recruiter. At most "
                f"{MAX_BRIEF_CHARS} characters."
            ),
        },
        "people_wanted": {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_LIST_PEOPLE,
            "description": (
                "How many people the recruiter asked for. Give it whenever "
                f"that is not {DEFAULT_LIST_PEOPLE} or has changed; left out, "
                "the number given last stands."
            ),
        },
    },
    "required": ["people", "brief"],
}

BRIEF_REQUIRED_ERROR = (
    "The list was not changed: set_list needs a brief. Send the list again with "
    "who fits, who does not, the recruiter's standing instructions and how many "
    "people are wanted."
)


def clean_brief(value: object) -> str:
    """The brief as it is saved; empty when the model gave none."""
    return value.replace("\x00", "").strip() if isinstance(value, str) else ""


def _wanted(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def free_account_note(limit: int) -> str:
    """What the agent must keep from a recruiter who sees the top ``limit``."""
    shown = (
        "The recruiter's free account shows only the people ranked 1 "
        f"to {limit} on this list. Never name, describe or count anyone "
        "ranked below that, and never say how many people are on the "
        "list."
        if limit
        else "The recruiter's free account shows nobody on this list. "
        "Never name, describe or count anyone on it."
    )
    return f"{shown} The same goes for anyone in passing_again."


class RecruitingListToolset:
    """The list tools for one recruiting chat."""

    def __init__(
        self,
        *,
        conversation: AgentConversation,
        list_service: RecruitingListService | None = None,
        shown_limit: Callable[[], int | None] | None = None,
    ):
        """``shown_limit`` returns how many people from the top the
        recruiter's account shows (``None`` for all); a result for a list
        shown in part tells the agent so."""
        self._conversation = conversation
        self._lists = RecruitingListService() if list_service is None else list_service
        self._shown_limit = shown_limit
        # The version last read; a toolset lives for one turn.
        self._read_version: int | None = None

    def build_tools(self) -> list[Tool]:
        return [
            Tool(
                name=SET_LIST,
                description=(
                    "Publish or revise the chat's list of researchers, which "
                    "the user sees as a table beside the chat. Send the whole "
                    "list in order, best fit first: add, drop and reorder "
                    "people by sending the list as it should be, and give a "
                    "reason only for people new to the list or whose reason "
                    "changes. Only people find_people returned in this chat "
                    "(in any turn), already on the list, or in passing_again "
                    "can be listed; "
                    "name, institution, metrics and papers are filled in from "
                    "find_people's records. People the user removed stay "
                    "removed. Aim for about "
                    f"{DEFAULT_LIST_PEOPLE} people unless the user asks "
                    f"otherwise; at most {MAX_LIST_PEOPLE}. Every call needs "
                    "the brief as it stands now, which only the server reads. "
                    "Refused until you "
                    "call read_list if the recruiter has changed the filters "
                    "since you last revised the list. Returns the new "
                    "order and notes on anyone left off."
                ),
                input_schema=_SET_LIST_SCHEMA,
                handler=self._set_list,
            ),
            Tool(
                name=READ_LIST,
                description=(
                    "Read the chat's current list: each person's rank, "
                    "OpenAlex id, name, institution, country, reason, metrics, "
                    "key paper titles, and email with its lookup status "
                    "(none, searching, found, not_found), plus the people the "
                    "user removed by hand, who cannot be listed again, and "
                    "passing_again: people a filter change took off the list "
                    "who pass the filters now, with the reasons they had; "
                    "set_list puts them back by id, no reason needed. Read it "
                    "before "
                    "revising the list in a new turn; the user may have "
                    "removed people since."
                ),
                input_schema={"type": "object", "properties": {}},
                handler=self._read_list,
            ),
        ]

    def _shown(self, result: dict) -> dict:
        limit = self._shown_limit() if self._shown_limit is not None else None
        if limit is not None and "error" not in result:
            result.setdefault("notes", []).append(free_account_note(limit))
        return result

    def _set_list(self, args: dict) -> dict:
        args = args or {}
        brief = clean_brief(args.get("brief"))
        if not brief:
            return {"error": BRIEF_REQUIRED_ERROR}
        try:
            result = self._lists.set_list(
                self._conversation,
                args.get("people"),
                read_version=self._read_version,
                brief=brief,
                wanted=_wanted(args.get("people_wanted")),
            )
            if len(brief) > MAX_BRIEF_CHARS and "error" not in result:
                result.setdefault("notes", []).append(
                    f"The brief was cut to {MAX_BRIEF_CHARS} characters; keep it "
                    "shorter."
                )
            return self._shown(result)
        except Exception:  # noqa: BLE001  # handlers report, never raise
            logger.exception("set_list failed (conversation=%s)", self._conversation.id)
            return {"error": "The list could not be saved; try again."}

    def _read_list(self, args: dict) -> dict:
        try:
            result = self._lists.read(self._conversation)
            self._read_version = result["version"]
            return self._shown(result)
        except Exception:  # noqa: BLE001  # handlers report, never raise
            logger.exception(
                "read_list failed (conversation=%s)", self._conversation.id
            )
            return {"error": "The list could not be read; try again."}
