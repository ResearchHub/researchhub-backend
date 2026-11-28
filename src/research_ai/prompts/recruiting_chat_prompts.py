"""Prompt builders for the ResearchHub Recruiting chat and its email lookup.

The chat's system prompt is the same on every turn and for every account; the
current list is read through ``read_list`` rather than carried in the prompt,
so list changes leave the cached prompt prefix unchanged. Whether the account
may look up emails is a per-turn fact the prompt explains: the ``find_emails``
tool is in the turn's toolset or not.
"""

import json

from research_ai.prompts._loader import load_template
from research_ai.services.recruiting_chat.list_service import (
    DEFAULT_LIST_PEOPLE,
    MAX_EMAIL_LOOKUPS,
    MAX_LIST_PEOPLE,
)


def build_recruiting_chat_system_prompt() -> str:
    """The system prompt for every turn of a recruiting chat."""
    return (
        load_template("recruiting_chat_system.txt")
        .replace("{{DEFAULT_PEOPLE}}", str(DEFAULT_LIST_PEOPLE))
        .replace("{{MAX_PEOPLE}}", str(MAX_LIST_PEOPLE))
        .replace("{{MAX_EMAIL_LOOKUPS}}", str(MAX_EMAIL_LOOKUPS))
    )


def build_contact_lookup_system_prompt() -> str:
    """The system prompt of one email lookup."""
    return load_template("recruiting_contact_lookup_system.txt")


def build_contact_lookup_user_prompt(query, max_papers: int) -> str:
    """The person an email lookup is for, from a ``ContactQuery``."""
    person = {
        "name": query.name,
        "institution": query.institution or None,
        "orcid_url": f"https://orcid.org/{query.orcid}" if query.orcid else None,
        "papers": [
            {
                key: paper.get(key)
                for key in ("title", "year", "url", "corresponding")
                if paper.get(key)
            }
            for paper in query.papers[:max_papers]
        ],
    }
    return "Find this researcher's public professional email address.\n\n" + json.dumps(
        person, ensure_ascii=False, indent=2
    )
