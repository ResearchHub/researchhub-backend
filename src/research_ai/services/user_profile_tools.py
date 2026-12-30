"""Read-only access to the acting user's public ResearchHub profile.

Agent workflows receive a scoped ``UserProfileToolset`` rather than a user id
chosen by the model.  That makes the identity boundary explicit: the tools can
only return the profile belonging to the user on whose behalf the agent is
already running, and the ORCID record and Google Scholar profile that profile
links to.
"""

import json
import logging
import re

import requests

from orcid.clients import OrcidClient
from orcid.identifiers import normalize_orcid
from research_ai.constants import BASE_FRONTEND_URL
from research_ai.services.agent.tools import Tool, Toolset
from research_ai.services.google_scholar import (
    SORT_CITED,
    SORT_RECENT,
    GoogleScholarClient,
    ScholarUnavailableError,
    scholar_user_id,
)
from research_ai.services.orcid_record import summarize_orcid_record
from utils.openalex import normalize_openalex_id

logger = logging.getLogger(__name__)

GET_USER_PROFILE = "get_user_profile"
GET_ORCID_RECORD = "get_orcid_record"
GET_GOOGLE_SCHOLAR_PROFILE = "get_google_scholar_profile"

_EMPTY_INPUT_SCHEMA = {"type": "object", "properties": {}}
_SCHOLAR_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "sort": {
            "type": "string",
            "enum": [SORT_CITED, SORT_RECENT],
            "description": (
                "Article order: most cited first (default) or most recent first."
            ),
        }
    },
}
_OTHER_SOURCES = (
    "Work from get_researcher_profile and the OpenAlex tools instead, and "
    "never invent a track record."
)
_MAX_DESCRIPTION_CHARS = 4000
_MAX_HEADLINE_CHARS = 1000
_MAX_EDUCATION_ENTRIES = 20
_MAX_EDUCATION_ENTRY_BYTES = 2048
_MAX_EDUCATION_PREVIEW_CHARS = 512
_MAX_OPENALEX_IDS = 10
_MAX_ORCID_CHARS = 100
_ORCID_ID = re.compile(r"\d{4}-\d{4}-\d{4}-\d{3}[\dX]")


def _text(value, *, max_chars: int | None = None) -> str | None:
    cleaned = str(value or "").strip()
    if not cleaned:
        return None
    return cleaned if max_chars is None else cleaned[:max_chars]


def _openalex_url(value) -> str | None:
    identifier = normalize_openalex_id(value)
    return f"https://openalex.org/{identifier}" if identifier else None


def _bounded_education(entries) -> list:
    """Keep education useful without letting arbitrary JSON flood a tool result."""
    bounded = []
    for entry in list(entries or [])[:_MAX_EDUCATION_ENTRIES]:
        serialized = json.dumps(entry, allow_nan=False)
        encoded = serialized.encode("utf-8")
        if len(encoded) <= _MAX_EDUCATION_ENTRY_BYTES:
            bounded.append(entry)
            continue
        bounded.append(
            {
                "truncated": True,
                "original_size_bytes": len(encoded),
                "preview": serialized[:_MAX_EDUCATION_PREVIEW_CHARS] + "…",
            }
        )
    return bounded


class UserProfileToolset:
    """Expose the acting user's public author profile to an agent, with the
    ORCID record and Google Scholar profile it links to.

    No selector is accepted from the model, so this cannot be used to inspect
    another account.  Email, authentication state, balances, permissions, and
    other private ``User`` fields are deliberately excluded.
    """

    def __init__(
        self,
        *,
        user,
        selected_author_ids: list[str] | None = None,
        orcid_client: OrcidClient | None = None,
        scholar_client: GoogleScholarClient | None = None,
    ):
        self._selected_author_ids = list(selected_author_ids or [])
        self._user = user
        self._orcid_client = orcid_client
        self._scholar_client = scholar_client

    def build_tools(self) -> list[Tool]:
        return [
            Tool(
                name=GET_USER_PROFILE,
                description=(
                    "Read the current user's public ResearchHub author profile. "
                    "Returns their name, bio, affiliation, education, public "
                    "research metrics and identifiers, plus profile pages such "
                    "as ResearchHub, ORCID, OpenAlex, LinkedIn, Google Scholar, "
                    "X/Twitter, and Facebook when supplied. Use it when the "
                    "request benefits from the user's background, expertise, "
                    "publication identity, or public profile links. To read "
                    "the linked ORCID record or Google Scholar profile itself, "
                    "use get_orcid_record or get_google_scholar_profile."
                ),
                input_schema=_EMPTY_INPUT_SCHEMA,
                handler=self._get_user_profile,
            ),
            Tool(
                name=GET_ORCID_RECORD,
                description=(
                    "Read the current user's public ORCID record, from the ORCID "
                    "iD on their ResearchHub profile: biography, keywords, "
                    "employment, education, distinctions, funding, and works "
                    "with DOIs. Use it when drafting or personalizing content "
                    "in the user's name, for their positions, grants and "
                    "publications as they list them."
                ),
                input_schema=_EMPTY_INPUT_SCHEMA,
                handler=self._get_orcid_record,
            ),
            Tool(
                name=GET_GOOGLE_SCHOLAR_PROFILE,
                description=(
                    "Read the current user's public Google Scholar profile, from "
                    "the Scholar link on their ResearchHub profile: affiliation, "
                    "research interests, citation metrics, co-authors, and up "
                    "to 100 articles with authors, venue, year and citation "
                    "counts. Use it when drafting or personalizing content in "
                    "the user's name, for their publication record and impact."
                ),
                input_schema=_SCHOLAR_INPUT_SCHEMA,
                handler=self._get_google_scholar_profile,
            ),
        ]

    def as_toolset(self) -> Toolset:
        return Toolset(self.build_tools())

    def _author(self):
        user = self._user
        return getattr(user, "author_profile", None) if user is not None else None

    def _get_orcid_record(self, _args: dict) -> dict:
        _, orcid = normalize_orcid(
            _text(getattr(self._author(), "orcid_id", None), max_chars=_MAX_ORCID_CHARS)
        )
        if not orcid or not _ORCID_ID.fullmatch(orcid.upper()):
            return {
                "status": "no_orcid",
                "guidance": f"The user's profile has no ORCID iD. {_OTHER_SOURCES}",
            }
        client = self._orcid_client or OrcidClient()
        try:
            record = client.get_record(orcid.upper())
        except requests.RequestException as exc:
            logger.warning("ORCID record read failed: %s", exc)
            return {"error": "The ORCID record could not be read. " + _OTHER_SOURCES}
        return {"status": "ready", "record": summarize_orcid_record(record)}

    def _get_google_scholar_profile(self, args: dict) -> dict:
        user_id = scholar_user_id(getattr(self._author(), "google_scholar", None))
        if not user_id:
            return {
                "status": "no_google_scholar",
                "guidance": (
                    "The user's profile has no Google Scholar profile link. "
                    + _OTHER_SOURCES
                ),
            }
        sort = SORT_RECENT if args.get("sort") == SORT_RECENT else SORT_CITED
        client = self._scholar_client or GoogleScholarClient()
        try:
            profile = client.profile(user_id, sort=sort)
        except ScholarUnavailableError as exc:
            return {"error": f"{exc} {_OTHER_SOURCES}"}
        return {"status": "ready", "profile": profile}

    def _get_user_profile(self, _args: dict) -> dict:
        user = self._user
        author = self._author()

        user_name = " ".join(
            part
            for part in (
                _text(getattr(user, "first_name", None)),
                _text(getattr(user, "last_name", None)),
            )
            if part
        )
        if author is None:
            return {
                "name": user_name or None,
                "profile": None,
                "identifiers": {},
                "links": {},
            }

        author_name = " ".join(
            part
            for part in (
                _text(getattr(author, "first_name", None)),
                _text(getattr(author, "last_name", None)),
            )
            if part
        )
        university = getattr(author, "university", None)
        orcid_value = _text(
            getattr(author, "orcid_id", None), max_chars=_MAX_ORCID_CHARS
        )
        orcid_url, orcid = normalize_orcid(orcid_value)
        openalex_ids = list(getattr(author, "openalex_ids", None) or [])[
            :_MAX_OPENALEX_IDS
        ]
        if self._selected_author_ids:
            openalex_ids = self._selected_author_ids
        openalex_urls = [
            url for url in (_openalex_url(value) for value in openalex_ids) if url
        ]

        links = {
            "researchhub": (
                f"{BASE_FRONTEND_URL.rstrip('/')}/user/{author.id}/overview"
                if getattr(author, "id", None)
                else None
            ),
            "orcid": orcid_url,
            "openalex": openalex_urls,
            "linkedin": _text(getattr(author, "linkedin", None)),
            "google_scholar": _text(getattr(author, "google_scholar", None)),
            "twitter": _text(getattr(author, "twitter", None)),
            "facebook": _text(getattr(author, "facebook", None)),
        }

        return {
            "name": author_name or user_name or None,
            "profile": {
                "id": getattr(author, "id", None),
                "headline": _text(
                    getattr(author, "headline", None), max_chars=_MAX_HEADLINE_CHARS
                ),
                "description": _text(
                    getattr(author, "description", None),
                    max_chars=_MAX_DESCRIPTION_CHARS,
                ),
                "affiliation": (
                    {
                        "name": _text(getattr(university, "name", None)),
                        "city": _text(getattr(university, "city", None)),
                    }
                    if university is not None
                    else None
                ),
                "country_code": _text(getattr(author, "country_code", None)),
                "education": _bounded_education(getattr(author, "education", None)),
                "research_metrics": {
                    "h_index": getattr(author, "h_index", None),
                    "i10_index": getattr(author, "i10_index", None),
                    "two_year_mean_citedness": getattr(
                        author, "two_year_mean_citedness", None
                    ),
                },
            },
            "identifiers": {
                "orcid": orcid,
                "openalex": openalex_urls,
            },
            "links": {key: value for key, value in links.items() if value},
        }
