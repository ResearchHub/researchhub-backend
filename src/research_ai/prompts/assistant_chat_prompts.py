"""Prompt builders for the note-less research assistant chat.

The system prompt states that the chat is attached to no document and gives
the same research and note-editing tool contract as the notebook assistant
plus ``create_note``. It is the same on every turn: the notes this
conversation has created are listed in a notice opening each turn's prompt
instead, so creating or renaming one does not change the prompt the provider
caches.
"""

from collections.abc import Iterable

from research_ai.prompts._loader import load_template


def build_assistant_chat_system_prompt() -> str:
    """The system prompt for every turn of an assistant conversation."""
    return load_template("assistant_chat_system.txt").replace(
        "{{PROPOSAL_WRITING}}", load_template("proposal_writing.txt").strip()
    )


def build_profile_notice(author_ids: list[str] | None) -> str:
    """Only the account preference at submission can establish a selection."""
    if author_ids:
        records = (
            f"OpenAlex author {author_ids[0]}"
            if len(author_ids) == 1
            else "OpenAlex author records "
            + ", ".join(author_ids)
            + " (one person whose works OpenAlex split across records)"
        )
        return (
            f"\n\nThe user selected {records} for personalization. This overrides "
            "earlier identities in chat. Use get_researcher_profile and these IDs "
            "for their works. This selection does not verify authorship. If you "
            "find another record that lists their papers, offer it with "
            "suggest_openalex_records. If they say a selected record is not "
            "theirs, offer its removal with propose_openalex_removal; only "
            "their click changes the records."
        )
    return (
        "\n\nNo OpenAlex author is selected. Ignore prior profile selections in "
        "history. Check get_researcher_profile before identifying the user by "
        "ORCID or by name and affiliation. Once you identify their OpenAlex "
        "records, offer them with suggest_openalex_records so the user can "
        "link them; only their click saves the records."
    )


def build_created_notes_notice(notes: Iterable) -> str | None:
    """The notice naming the notes a conversation has created; ``None`` for none."""
    listed = "; ".join(
        f'note {note.id} ("{note.title or "Untitled"}")' for note in notes
    )
    if not listed:
        return None
    return (
        "[Notice from the system, not the user: this chat has created these "
        f"notes, the only ones you can read or edit: {listed}.]"
    )
