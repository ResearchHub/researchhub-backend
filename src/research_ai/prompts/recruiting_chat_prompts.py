"""Prompt builder for the ResearchHub Recruiting chat.

The system prompt is the same on every turn; the current list is read through
``read_list`` rather than carried in the prompt, so list changes leave the
cached prompt prefix unchanged.
"""

from research_ai.prompts._loader import load_template
from research_ai.services.recruiting_chat.list_service import (
    DEFAULT_LIST_PEOPLE,
    MAX_LIST_PEOPLE,
)


def build_recruiting_chat_system_prompt() -> str:
    """The system prompt for every turn of a recruiting chat."""
    return (
        load_template("recruiting_chat_system.txt")
        .replace("{{DEFAULT_PEOPLE}}", str(DEFAULT_LIST_PEOPLE))
        .replace("{{MAX_PEOPLE}}", str(MAX_LIST_PEOPLE))
    )
