"""Researcher-profile read tool for the notebook chat agent.

Prefers the user's selected OpenAlex author over inferred expert matches. Read-only and
scoped to the conversation's user: no selector is accepted from the model,
mirroring ``UserProfileToolset``'s identity boundary.
"""

import logging

from research_ai.services.agent import Tool, Toolset
from research_ai.services.researcher_profile.user_expert import expert_for_user
from user.models import ResearcherProfile, User

logger = logging.getLogger(__name__)

GET_RESEARCHER_PROFILE = "get_researcher_profile"

_EMPTY_INPUT_SCHEMA = {"type": "object", "properties": {}}
_PROFILE_KEYS = ("schema_version", "built_at", "resolution", "works", "capabilities")


class ResearcherProfileToolset:
    """Read the acting user's expert researcher profile."""

    def __init__(self, *, user: User, selected_author_ids: list[str] | None = None):
        self._selected_author_ids = list(selected_author_ids or [])
        self._user = user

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
            )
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
