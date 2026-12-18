"""Tools that read and fill a GRANT note's Details form (``GrantSettings``).

The reads and writes themselves are ``note.services.grant_details_service``'s;
these tools add access checks. Nothing here publishes: the live ``Grant`` is
created when the user publishes.
"""

import logging
from collections.abc import Callable

from note.models import Note
from note.services.grant_details_service import (
    MAX_DESCRIPTION_CHARS,
    VISIBILITY_CHOICES,
    DraftDetailsError,
    read_grant_details,
    update_grant_details,
)
from research_ai.services.agent import Tool, Toolset
from researchhub_document.related_models.constants.document_type import GRANT

logger = logging.getLogger(__name__)

READ_RFP_DETAILS = "read_rfp_details"
UPDATE_RFP_DETAILS = "update_rfp_details"
_NOTE_ID_SCHEMA = {
    "type": "integer",
    "description": "Id of the RFP (GRANT) note.",
}


class RFPDetailsToolset:
    """Read and fill the Details form of the RFP notes ``get_note`` resolves.

    Pass the note tools' resolver so a note created this turn is in scope.
    """

    def __init__(self, *, user, get_note: Callable[[object], Note | None]):
        self._user = user
        self._get_note = get_note

    def build_tools(self) -> list[Tool]:
        return [
            Tool(
                name=READ_RFP_DETAILS,
                description=(
                    "Read the Details form of an RFP (GRANT) note: funding "
                    "amount in USD, organization, short description, contacts, "
                    "and whether applications are private or public. These "
                    "are the values the RFP is published with, separate from "
                    "the note body. `missing` lists what publishing still "
                    "needs; the cover image (`cover_image`) isn't part of "
                    "this form. Use it to tell the user what is filled in "
                    "or still missing, and before replacing a value they may "
                    "have entered themselves. Once the RFP is published it "
                    "returns the live terms, with `published` true."
                ),
                input_schema={
                    "type": "object",
                    "properties": {"note_id": _NOTE_ID_SCHEMA},
                    "required": ["note_id"],
                },
                handler=self._read_rfp_details,
            ),
            Tool(
                name=UPDATE_RFP_DETAILS,
                description=(
                    "Fill in the Details form of an RFP (GRANT) note. Pass only "
                    "the fields you are changing; a field that is null or left "
                    "out keeps its current value. Set the amount, organization, "
                    "contacts, and application visibility only to values the "
                    "user gave or confirmed -- never invent one or pass a "
                    "placeholder. This saves the draft form only: the user "
                    "still reviews it and publishes, and a published RFP's "
                    "Details cannot be changed here."
                ),
                # Nullable so a model that sends every key need not invent values.
                input_schema={
                    "type": "object",
                    "properties": {
                        "note_id": _NOTE_ID_SCHEMA,
                        "amount": {
                            "type": ["number", "null"],
                            "exclusiveMinimum": 0,
                            "description": (
                                "Total funding offered, in US dollars (the "
                                "currency is always USD), as a plain number "
                                "such as 50000."
                            ),
                        },
                        "organization": {
                            "type": ["string", "null"],
                            "description": (
                                "Name of the funding organization. An empty "
                                "string clears it."
                            ),
                        },
                        "description": {
                            "type": ["string", "null"],
                            "maxLength": MAX_DESCRIPTION_CHARS,
                            "description": (
                                "Short summary of what the RFP funds, a few "
                                "sentences; the full call belongs in the note "
                                "body. An empty string clears it."
                            ),
                        },
                        "contact_user_ids": {
                            "type": ["array", "null"],
                            "items": {"type": "integer"},
                            "description": (
                                "ResearchHub user ids of the people who manage "
                                "this RFP; replaces the current contacts, and "
                                "an empty list clears them. For the user "
                                "themself use current_user.user_id from "
                                "read_rfp_details. These are user ids, not "
                                "author-profile ids -- never guess one."
                            ),
                        },
                        "application_visibility": {
                            "type": ["string", "null"],
                            "enum": [*VISIBILITY_CHOICES, None],
                            "description": (
                                "PRIVATE: applicants' proposals must be "
                                "private. PUBLIC: they must be public. "
                                "OPTIONAL: each applicant chooses."
                            ),
                        },
                    },
                    "required": ["note_id"],
                },
                handler=self._update_rfp_details,
            ),
        ]

    def as_toolset(self) -> Toolset:
        return Toolset(self.build_tools())

    # -- handlers ---------------------------------------------------------

    def _read_rfp_details(self, args: dict) -> dict:
        note_id = (args or {}).get("note_id")
        try:
            note, error = self._rfp_note(note_id)
            if error is not None:
                return error
            return read_grant_details(note, self._user)
        except Exception:  # noqa: BLE001 - tool failures are model-readable
            logger.exception("RFP details read failed for note %s", note_id)
            return {"error": "RFP details are temporarily unavailable"}

    def _update_rfp_details(self, args: dict) -> dict:
        args = args or {}
        note_id = args.get("note_id")
        try:
            # Access before arguments: an unreachable note is answered the same
            # way whatever the model asked for.
            note, error = self._editable_rfp_note(note_id)
            if error is not None:
                return error
            try:
                details = update_grant_details(note, self._user, args)
            except DraftDetailsError as exc:
                return {"error": str(exc)}
            return {**details, "saved": True}
        except Exception:  # noqa: BLE001 - tool failures are model-readable
            logger.exception("RFP details write failed for note %s", note_id)
            return {"error": "updating RFP details is temporarily unavailable"}

    # -- helpers ----------------------------------------------------------

    def _rfp_note(self, note_id) -> tuple[Note | None, dict | None]:
        """The readable note ``note_id`` when it is an RFP draft."""
        note = self._get_note(note_id)
        if note is None:
            return None, {"error": f"note {note_id} not found or not accessible"}
        if note.document_type != GRANT:
            return None, {
                "error": (
                    f"note {note.id} is not an RFP (GRANT) note; only an RFP "
                    "has a Details form"
                )
            }
        return note, None

    def _editable_rfp_note(self, note_id) -> tuple[Note | None, dict | None]:
        """The RFP draft ``note_id`` when the user may change it."""
        note, error = self._rfp_note(note_id)
        if error is not None:
            return None, error
        permissions = note.permissions
        if not (
            permissions.has_admin_user(self._user)
            or permissions.has_editor_user(self._user)
        ):
            return None, {"error": f"no edit permission on note {note.id}"}
        return note, None
