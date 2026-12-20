"""A tool that reads a research proposal (PREREGISTRATION) note's Details.

The user fills them in on the page, often while the assistant writes the first
draft, so the assistant reads them instead of guessing: the funding goal, the
authors, the visibility, and the RFP the proposal applies to. The read itself
is ``note.services.proposal_details_service``'s; this tool adds the access
checks and the authors. Nothing here changes the note.
"""

import logging
from collections.abc import Callable

from note.models import Note
from note.services.proposal_details_service import read_proposal_details
from research_ai.services.agent import Tool, Toolset
from researchhub_document.related_models.constants.document_type import (
    PREREGISTRATION,
)

logger = logging.getLogger(__name__)

READ_PROPOSAL_DETAILS = "read_proposal_details"


class ProposalDetailsToolset:
    """Read the Details of the proposal notes ``get_note`` resolves.

    Pass the note tools' resolver so a note created this turn is in scope.
    """

    def __init__(self, *, user, get_note: Callable[[object], Note | None]):
        self._user = user
        self._get_note = get_note

    def build_tools(self) -> list[Tool]:
        return [
            Tool(
                name=READ_PROPOSAL_DETAILS,
                description=(
                    "Read the Details of a research proposal (PREREGISTRATION) "
                    "note: its funding goal in USD, its authors in byline "
                    "order, whether it is public or private, and the RFP it "
                    "applies to with the terms that constrain it. The user "
                    "fills these in on the page, possibly while you write, "
                    "separately from the note body; a null value is one they "
                    "have not set. `missing` lists what they still need to "
                    "fill in. Use it before writing the budget or naming the "
                    "team, and again just before your final reply. Once the "
                    "proposal is published it returns the live values, with "
                    "`published` true."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "note_id": {
                            "type": "integer",
                            "description": "Id of the proposal (PREREGISTRATION) note.",
                        }
                    },
                    "required": ["note_id"],
                },
                handler=self._read_proposal_details,
            )
        ]

    def as_toolset(self) -> Toolset:
        return Toolset(self.build_tools())

    # -- handlers ---------------------------------------------------------

    def _read_proposal_details(self, args: dict) -> dict:
        note_id = (args or {}).get("note_id")
        try:
            note = self._get_note(note_id)
            if note is None:
                return {"error": f"note {note_id} not found or not accessible"}
            if note.document_type != PREREGISTRATION:
                return {
                    "error": (
                        f"note {note.id} is not a research proposal "
                        "(PREREGISTRATION) note; only a proposal has these Details"
                    )
                }
            details = read_proposal_details(note)
            post = getattr(note, "post", None)
            # Publishing copies the byline to the post, which keeps it from then.
            authors = (post or note).ordered_authors
            author = getattr(self._user, "author_profile", None)
            return {
                **details,
                "authors": [_author_ref(each) for each in authors],
                "current_user": None if author is None else _author_ref(author),
                # The service lists what the draft API's submission needs. In
                # the web app a public proposal needs no RFP, the publish
                # dialog makes the cover and the assistant names the note, so
                # only the funding goal is left to the user.
                "missing": [
                    field for field in details["missing"] if field == "funding_goal"
                ],
            }
        except Exception:  # noqa: BLE001 - tool failures are model-readable
            logger.exception("proposal details read failed for note %s", note_id)
            return {"error": "proposal details are temporarily unavailable"}


def _author_ref(author) -> dict:
    return {"author_id": author.id, "name": author.full_name.strip()}
