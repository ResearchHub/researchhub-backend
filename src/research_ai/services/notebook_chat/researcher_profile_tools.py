"""Researcher-profile tools for the notebook chat agent.

Prefers the user's selected OpenAlex author over inferred expert matches. Scoped
to the conversation's user, mirroring ``UserProfileToolset``'s identity
boundary. Nothing here writes the account's selection: the model can only
suggest records to link or remove, and the user applies them in the app.
"""

import logging

from requests import RequestException

from research_ai.services.agent import Tool, Toolset
from research_ai.services.researcher_profile.user_expert import expert_for_user
from user.models import ResearcherProfile, User
from user.services.researcher_profile_service import (
    AUTHOR_ID,
    MAX_SELECTED_AUTHORS,
    AuthorNotFoundError,
    ResearcherProfileService,
)
from utils.openalex import normalize_openalex_id

logger = logging.getLogger(__name__)

GET_RESEARCHER_PROFILE = "get_researcher_profile"
SUGGEST_OPENALEX_RECORDS = "suggest_openalex_records"
PROPOSE_OPENALEX_REMOVAL = "propose_openalex_removal"

_AUTHOR_IDS_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "openalex_author_ids": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": MAX_SELECTED_AUTHORS,
            "description": "OpenAlex author IDs, such as A5023888391.",
        }
    },
    "required": ["openalex_author_ids"],
}


def _author_ids(args: dict) -> list[str] | dict:
    """The requested IDs, normalized and each once, or a model-readable error."""
    requested = args.get("openalex_author_ids")
    if not isinstance(requested, list) or not requested:
        return {"error": "openalex_author_ids must list at least one ID"}
    identifiers = []
    for value in requested[:MAX_SELECTED_AUTHORS]:
        identifier = normalize_openalex_id(str(value)).upper()
        if not AUTHOR_ID.fullmatch(identifier):
            return {"error": f"{value!r} is not an OpenAlex author ID"}
        if identifier not in identifiers:
            identifiers.append(identifier)
    return identifiers


_EMPTY_INPUT_SCHEMA = {"type": "object", "properties": {}}
_PROFILE_KEYS = ("schema_version", "built_at", "resolution", "works", "capabilities")


class ResearcherProfileToolset:
    """Read the acting user's expert researcher profile."""

    def __init__(
        self,
        *,
        user: User,
        selected_author_ids: list[str] | None = None,
        profiles: ResearcherProfileService | None = None,
    ):
        self._selected_author_ids = list(selected_author_ids or [])
        self._user = user
        self._profiles = profiles or ResearcherProfileService()

    def build_tools(self) -> list[Tool]:
        return [
            Tool(
                name=GET_RESEARCHER_PROFILE,
                description=(
                    "Read the expert researcher profile ResearchHub holds for "
                    "the current user, when one exists: their resolved "
                    "OpenAlex identity, key works, and demonstrated lab "
                    "capabilities backed by their papers. Use it to ground "
                    "drafting in what the user's record actually supports. "
                    "It may be absent, partial, or unresolved; work from "
                    "get_user_profile and the OpenAlex tools then."
                ),
                input_schema=_EMPTY_INPUT_SCHEMA,
                handler=self._get_researcher_profile,
            ),
            Tool(
                name=SUGGEST_OPENALEX_RECORDS,
                description=(
                    "Suggest OpenAlex author records that you believe are the "
                    "current user's own, so they can link them to their "
                    "ResearchHub account. This saves nothing: the app shows "
                    "the records under your message with a button, and only "
                    "the user's click links them. Use it once you have good "
                    "evidence (ORCID, name with affiliation, or papers the user "
                    "named), and include every record that lists their papers, "
                    "since OpenAlex sometimes splits one person across "
                    "several. Never suggest records for anyone but the user, "
                    "and never say records are linked until "
                    "get_researcher_profile shows them."
                ),
                input_schema=_AUTHOR_IDS_INPUT_SCHEMA,
                handler=self._suggest_openalex_records,
            ),
            Tool(
                name=PROPOSE_OPENALEX_REMOVAL,
                description=(
                    "Propose removing OpenAlex author records from the current "
                    "user's ResearchHub account, for example records they say "
                    "are not theirs. This removes nothing: the app shows the "
                    "records under your message with a button, and only the "
                    "user's click removes them. Only records linked to the "
                    "account can be proposed; never say a record is removed "
                    "until get_researcher_profile no longer shows it."
                ),
                input_schema=_AUTHOR_IDS_INPUT_SCHEMA,
                handler=self._propose_openalex_removal,
            ),
        ]

    def as_toolset(self) -> Toolset:
        return Toolset(self.build_tools())

    def _selected_profile(self):
        selection = (
            ResearcherProfile.objects.select_related("ai_enrichment")
            .filter(user=self._user, openalex_author_ids=self._selected_author_ids)
            .first()
        )
        enrichment = getattr(selection, "ai_enrichment", None)
        profile = enrichment.profile if enrichment else {}
        authors = selection.authors if selection else []
        return {
            "status": "ready" if profile else "partial",
            "profile": {
                "resolution": {
                    **(authors[0] if authors else {}),
                    "openalex_author_id": self._selected_author_ids[0],
                    "openalex_author_ids": self._selected_author_ids,
                    "records": authors,
                    "source": "user_selected",
                },
                "built_at": profile.get("built_at"),
                "works": profile.get("works", []),
                "capabilities": profile.get("capabilities", []),
            },
            "guidance": (
                "These records are one person. Use get_author_works with each "
                "selected ID for more papers."
            ),
        }

    def _get_researcher_profile(self, _args: dict) -> dict:
        try:
            if self._selected_author_ids:
                return self._selected_profile()
            expert = expert_for_user(self._user)
        except Exception:  # noqa: BLE001 - tool failures are model-readable
            logger.exception("researcher profile read failed")
            return {"error": "researcher profile is temporarily unavailable"}
        profile = expert.profile if expert is not None else None
        if not isinstance(profile, dict) or not profile:
            return {
                "status": "no_profile",
                "guidance": (
                    "ResearchHub has no expert profile for this user. Work "
                    "from get_user_profile and the OpenAlex tools instead, "
                    "and never invent a track record."
                ),
            }
        return {
            "status": "ready",
            "profile": {key: profile.get(key) for key in _PROFILE_KEYS},
        }

    def _suggest_openalex_records(self, args: dict) -> dict:
        identifiers = _author_ids(args)
        if isinstance(identifiers, dict):
            return identifiers
        try:
            records = self._profiles.fetch_authors(identifiers)
        except AuthorNotFoundError:
            return {"error": "OpenAlex has no author for one of these IDs"}
        except RequestException:
            logger.warning("OpenAlex lookup for suggested records failed")
            return {"error": "OpenAlex is temporarily unavailable"}
        linked = set(ResearcherProfile.selected_author_ids(self._user.id))
        records = [r for r in records if r["openalex_author_id"] not in linked]
        if not records:
            return {
                "status": "already_linked",
                "guidance": "These records are already linked to the account.",
            }
        return {
            "status": "suggested",
            "records": records,
            "guidance": (
                "Nothing is saved. The user sees these records under your "
                "message with a button to link them; tell them to check and "
                "confirm there, not to reply yes."
            ),
        }

    def _propose_openalex_removal(self, args: dict) -> dict:
        identifiers = _author_ids(args)
        if isinstance(identifiers, dict):
            return identifiers
        linked = (
            ResearcherProfile.objects.filter(user=self._user)
            .values_list("authors", flat=True)
            .first()
        ) or []
        by_id = {author.get("openalex_author_id"): author for author in linked}
        records = [by_id[i] for i in identifiers if i in by_id]
        if not records:
            return {
                "status": "not_linked",
                "guidance": "None of these records is linked to the account.",
            }
        return {
            "status": "proposed",
            "records": records,
            "not_linked": [i for i in identifiers if i not in by_id],
            "guidance": (
                "Nothing is removed. The user sees these records under your "
                "message with a button to remove them; tell them to confirm "
                "there, not to reply yes."
            ),
        }
