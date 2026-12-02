"""The recruiting agent's ``find_emails`` tool, for extended accounts only.

The workflow adds it to a turn only when the acting user is extended
(``RecruitingPassService.is_extended``), so its presence is the per-turn fact
the system prompt explains. The lookups are ``contact_service``'s; the tool
reports each person's status and never the addresses themselves, which the
list shows with their sources.
"""

import logging

from research_ai.models import AgentConversation
from research_ai.services.agent import Tool
from research_ai.services.recruiting_chat.contact_service import (
    RecruitingContactService,
)
from research_ai.services.recruiting_chat.list_service import MAX_EMAIL_LOOKUPS

logger = logging.getLogger(__name__)

FIND_EMAILS = "find_emails"

_SCHEMA = {
    "type": "object",
    "properties": {
        "openalex_ids": {
            "type": "array",
            "minItems": 1,
            "maxItems": MAX_EMAIL_LOOKUPS,
            "items": {"type": "string"},
            "description": "OpenAlex ids of people on the list, e.g. A5023888391.",
        }
    },
    "required": ["openalex_ids"],
}


class RecruitingContactToolset:
    """``find_emails`` for one recruiting chat."""

    def __init__(
        self,
        *,
        conversation: AgentConversation,
        contact_service: RecruitingContactService | None = None,
    ):
        self._conversation = conversation
        self._contacts = (
            RecruitingContactService() if contact_service is None else contact_service
        )

    def build_tools(self) -> list[Tool]:
        return [
            Tool(
                name=FIND_EMAILS,
                description=(
                    "Look up public professional email addresses for people "
                    "on the list, only when the recruiter asks for them. "
                    "Searches the open web (institution and lab pages, "
                    "papers' corresponding-author lines) and saves each "
                    "address found on the list with the page it came from, "
                    "plus a LinkedIn profile link when one is found; an "
                    "address is never guessed. At most "
                    f"{MAX_EMAIL_LOOKUPS} people per call. Returns how many "
                    "addresses and LinkedIn profiles were found and each "
                    "person's email status: found, not_found, "
                    "searching (already being looked up), or not_on_list. "
                    "Takes a minute or more."
                ),
                input_schema=_SCHEMA,
                handler=self._find_emails,
            )
        ]

    def _find_emails(self, args: dict) -> dict:
        try:
            return self._contacts.find_emails(
                self._conversation, (args or {}).get("openalex_ids")
            )
        except Exception:  # noqa: BLE001  # handlers report, never raise
            logger.exception(
                "find_emails failed (conversation=%s)", self._conversation.id
            )
            return {"error": "The email lookup failed; try again."}
