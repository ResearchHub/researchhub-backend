"""Prompt builders for the Scientist Finder chat, its email lookup and refills.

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
    MAX_BRIEF_CHARS,
    MAX_EMAIL_LOOKUPS,
    MAX_LIST_PEOPLE,
    MAX_REASON_CHARS,
)


def build_recruiting_chat_system_prompt() -> str:
    """The system prompt for every turn of a recruiting chat."""
    return (
        load_template("recruiting_chat_system.txt")
        .replace("{{DEFAULT_PEOPLE}}", str(DEFAULT_LIST_PEOPLE))
        .replace("{{MAX_PEOPLE}}", str(MAX_LIST_PEOPLE))
        .replace("{{MAX_BRIEF}}", str(MAX_BRIEF_CHARS))
        .replace("{{MAX_EMAIL_LOOKUPS}}", str(MAX_EMAIL_LOOKUPS))
    )


def build_contact_lookup_system_prompt() -> str:
    """The system prompt of one email and LinkedIn lookup."""
    return load_template("recruiting_contact_lookup_system.txt")


def build_contact_lookup_user_prompt(query, max_papers: int) -> str:
    """The person an email and LinkedIn lookup is for, from a ``ContactQuery``."""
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
    return (
        "Find this researcher's public professional email address and LinkedIn "
        "profile.\n\n" + json.dumps(person, ensure_ascii=False, indent=2)
    )


def build_refill_pick_system_prompt() -> str:
    """The system prompt of the call that picks people for a refill."""
    return load_template("recruiting_refill_pick_system.txt")


def build_refill_pick_user_prompt(material) -> str:
    """What a refill chooses from, from a ``refill_list.Material``."""
    return _as_json(
        {
            "brief": material.brief,
            "messages_since": material.messages,
            "filters": material.filters,
            "wanted": material.wanted,
            "list": material.listed,
            "candidates": material.candidates,
            "taken_off_earlier": material.rechecks,
        }
    )


def build_refill_reasons_system_prompt() -> str:
    """The system prompt of the calls that write a refill's reasons."""
    return load_template("recruiting_refill_reasons_system.txt").replace(
        "{{MAX_REASON_CHARS}}", str(MAX_REASON_CHARS)
    )


def build_refill_reasons_user_prompt(material, people: list[dict]) -> str:
    """The people one call writes reasons for."""
    return _as_json(
        {
            "brief": material.brief,
            "messages_since": material.messages,
            "people": people,
        }
    )


def _as_json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
