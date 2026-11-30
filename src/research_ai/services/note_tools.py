"""Notebook note tools for the agent core.

``NoteToolset`` lets an agent read and edit Tiptap notes on behalf of a
specific user. Reads hand the model a bounded window of the note's top-level
blocks in the compact dialect of ``utils.prosemirror``, indexed by global
position, plus a version id. Edits are block-level operations
(insert/replace/delete) against those indices, guarded by that version id
(optimistic concurrency), with the new
blocks validated against the vendored editor schema before anything is
stored. Tool traffic thus stays proportional to the change, not to the note:
the model never receives or regenerates the parts of the document it is not
touching. Each edit appends a new ``NoteContent`` version rather than
mutating in place, so any agent edit is recoverable from history.

Stored note content parses against the vendored schema (pre-schema content
has been cleaned up), so a note that somehow does not is reported to the
model as an error rather than served in a degraded form. A note with no
version yet reads as ``blocks: null`` and is populated by a first insert.

Permission checks mirror the HTTP layer on the note's unified document:
reads use the ``HasAccessPermission`` predicate (any non-NO_ACCESS
permission), writes the stricter ``HasEditingPermission`` one (editor or
admin). A toolset built for a single-note surface can additionally be
scoped with ``note_ids``; notes outside the scope get the same not-found
error as inaccessible ones. A surface that starts without a note can pass a
``note_creator`` to expose ``create_note``; a note it creates joins the scope
for the rest of the turn. ``rename_note`` retitles a note under the same write
check and, like a rename through the note API, tells an open notebook.

Stored documents carry editor scaffolding (uuid block ids and a trailing
empty paragraph; see ``utils.prosemirror.editor_shape``) that is hidden from
the model: reads omit it, edits apply against the note without it, and every
saved version gets it back. A stale edit returns the note's current version
so the model can re-apply against it, and ``changed_notes_notice`` tells a new
turn which notes changed since the model last saw them.

The reads and edits themselves are ``note.services.note_block_service``'s;
these tools add access checks, argument parsing and model-facing messages.
"""

import logging
from collections.abc import Callable, Collection, Iterable, Iterator

from note.related_models.note_model import Note, NoteContent
from note.services.note_block_service import (
    MAX_BLOCKS_PER_READ,
    InvalidBlockEditsError,
    NoteBlockService,
    StaleVersionError,
    VersionNotFoundError,
    VersionRequiredError,
    normalize_title,
)
from note.services.note_content_service import NoteContentService
from research_ai.services.agent import (
    Message,
    Tool,
    ToolResultBlock,
    Toolset,
    ToolUseBlock,
)
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
)

logger = logging.getLogger(__name__)

READ_NOTE = "read_note"
EDIT_NOTE = "edit_note"
RENAME_NOTE = "rename_note"
CREATE_NOTE = "create_note"
_CREATABLE_NOTE_TYPES = (PREREGISTRATION, GRANT)

_BLOCK_FORMAT = (
    "Blocks use a compact Tiptap form: a bare string directly in the "
    "top-level blocks array is a plain paragraph. Inside a node's `content`, "
    "a bare string is unmarked inline text. A list is "
    '{"type": "bulletList", "content": [{"type": "listItem", '
    '"content": [{"type": "paragraph", "content": ["Bullet text"]}]}]}. '
    "Attributes equal to the editor default are omitted. Marked text is a "
    "text node, e.g. "
    '{"type": "text", "text": "Smith 2024", "marks": [{"type": "bold"}, '
    '{"type": "link", "attrs": {"href": "https://..."}}]}; reference URLs '
    "must be link marks like this, never Markdown link syntax."
)
# Only edit_note needs to know what it may write.
_EDIT_FORMAT = (
    "Node types: paragraph, heading (attrs.level), bulletList, orderedList, "
    "taskList/taskItem (attrs.checked), codeBlock (attrs.language), "
    "blockquoteFigure, table/tableRow/tableCell, horizontalRule, hardBreak. "
    'Math: {"type": "blockMath", "attrs": {"latex": "E = mc^2"}}, or '
    "inlineMath with the same attrs inside a paragraph. Marks: bold, italic, "
    "underline, strike, code, subscript, superscript, highlight, link. Never "
    "write test content into the user's note."
)


class NoteToolset:
    """Note read/edit tools acting with ``user``'s permissions.

    ``note_ids``, when given, restricts every tool to those notes regardless
    of what else the user could access. ``note_creator``, when given, adds a
    ``create_note`` tool: it is called with the title and document type and
    returns the new ``Note`` (owned by ``user``); the toolset widens
    ``note_ids`` to include it.

    Best-effort contract: handlers never raise; failures come back to the
    model as ``{"error": ...}`` so a bad note id or a stale edit is a turn
    the agent can recover from, not an aborted run.
    """

    def __init__(
        self,
        *,
        user,
        service: NoteContentService | None = None,
        note_ids: Collection[int] | None = None,
        note_creator: Callable[[str, str], Note] | None = None,
    ):
        self._user = user
        self._blocks = NoteBlockService(service)
        self._note_ids = None if note_ids is None else set(note_ids)
        self._note_creator = note_creator

    # -- tool construction ------------------------------------------------

    def build_tools(self) -> list[Tool]:
        tools = []
        if self._note_creator is not None:
            tools.append(
                Tool(
                    name=CREATE_NOTE,
                    description=(
                        "Create a new, empty notebook note owned by the user "
                        "and return its note_id. Use it when the user wants "
                        "something drafted, saved, or kept as a document "
                        "rather than answered in chat, and no suitable note "
                        "exists yet. The note has no content: populate it "
                        "with an edit_note insert (expected_version_id null)."
                    ),
                    input_schema={
                        "type": "object",
                        "properties": {
                            "title": {
                                "type": "string",
                                "description": "A short title for the note.",
                            },
                            "document_type": {
                                "type": "string",
                                "enum": list(_CREATABLE_NOTE_TYPES),
                                "description": (
                                    "GRANT for an RFP or call for proposals; "
                                    "PREREGISTRATION for a research proposal or "
                                    "funding application (including an RFP response). "
                                    "Only these two document types can be created."
                                ),
                            },
                        },
                        "required": ["title", "document_type"],
                    },
                    handler=self._create_note,
                )
            )
        return tools + [
            Tool(
                name=READ_NOTE,
                description=(
                    "Read a ResearchHub notebook note. Returns the note "
                    "title, the version_id that edit_note requires, "
                    "total block_count, and a bounded window of the note body "
                    "as `blocks`: a map from global top-level block index "
                    '("0", "1", ...) to that block. Use start_block and '
                    "max_blocks to continue through a long note; next_start_block "
                    "is null at the end. On the first read, use start_block 0 "
                    "and omit version_id or set it to null to fetch the latest "
                    "version. Version ids are database row ids, not revision "
                    "numbers: never guess them or use 0 as a default. "
                    "Pass the first response's version_id "
                    "on every continuation read so all pages come from the same "
                    "immutable note version. "
                    f"{_BLOCK_FORMAT} A note with no content yet reads as "
                    "`blocks` null; populate it with an insert."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "note_id": {
                            "type": "integer",
                            "description": "Id of the note to read.",
                        },
                        "start_block": {
                            "type": "integer",
                            "minimum": 0,
                            "description": "First global block index (default 0).",
                        },
                        "max_blocks": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_BLOCKS_PER_READ,
                            "description": (
                                "Maximum blocks to return (default and limit 50)."
                            ),
                        },
                        "version_id": {
                            "type": ["integer", "null"],
                            "description": (
                                "Omit or use null on the first read to fetch "
                                "the latest version. Otherwise use the exact "
                                "database row id returned by read_note or "
                                "edit_note; never guess a revision number. "
                                "A non-null id is required when start_block "
                                "is greater than 0."
                            ),
                        },
                    },
                    "required": ["note_id"],
                },
                handler=self._read_note,
            ),
            Tool(
                name=EDIT_NOTE,
                eager_input_streaming=True,
                description=(
                    "Edit a note with block operations: insert new blocks at "
                    "a position, replace an inclusive range of blocks, or "
                    "delete one. Indices refer to the `blocks` map from "
                    "read_note; all edits in one call apply together against "
                    "that same numbering, so they never shift each other. "
                    "Call edit_note directly, including retries; it is not "
                    "available inside code_execution. Pass edits as an actual "
                    "array of operation objects, never a JSON-encoded string. "
                    "Pass the version_id from your latest read_note or "
                    "edit_note result as expected_version_id; if the note "
                    "changed since (e.g. the user edited it), the edit is "
                    "rejected as stale and the result's `current` holds the "
                    "note's current version to re-apply your edit against. "
                    "Send only the blocks you are changing -- "
                    "untouched blocks stay exactly as stored. "
                    f"{_BLOCK_FORMAT} {_EDIT_FORMAT} New blocks are validated "
                    "against the editor schema; invalid ones reject the whole "
                    "edit. Each edit is saved as a new version, so prior "
                    "content is kept as history."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "note_id": {
                            "type": "integer",
                            "description": "Id of the note to edit.",
                        },
                        "expected_version_id": {
                            "type": ["integer", "null"],
                            "description": (
                                "version_id from the latest read_note or "
                                "edit_note result. Pass null for a freshly "
                                "created note when create_note or read_note "
                                "reported no version."
                            ),
                        },
                        "edits": {
                            "type": "array",
                            "minItems": 1,
                            "description": (
                                "Operations on the block indices you read, "
                                "applied as one batch. Supply an array, not a "
                                "string containing JSON. Example: "
                                '[{"op": "insert", "at": 0, '
                                '"blocks": ["Paragraph text"]}]'
                            ),
                            "items": {
                                "type": "object",
                                "properties": {
                                    "op": {
                                        "type": "string",
                                        "enum": ["insert", "replace", "delete"],
                                    },
                                    "at": {
                                        "type": "integer",
                                        "description": (
                                            "insert: position to insert before "
                                            "(0 = start, block_count = end)."
                                        ),
                                    },
                                    "from": {
                                        "type": "integer",
                                        "description": (
                                            "replace/delete: first block index."
                                        ),
                                    },
                                    "to": {
                                        "type": "integer",
                                        "description": (
                                            "replace/delete: last block index, "
                                            "inclusive."
                                        ),
                                    },
                                    "blocks": {
                                        "type": "array",
                                        "items": {"type": ["object", "string"]},
                                        "description": (
                                            "insert/replace: new blocks in the "
                                            "compact form read_note returns."
                                        ),
                                    },
                                },
                                "required": ["op"],
                            },
                        },
                    },
                    "required": ["note_id", "expected_version_id", "edits"],
                },
                handler=self._edit_note,
            ),
            Tool(
                name=RENAME_NOTE,
                description=(
                    "Rename a note. Use it to give a note a short, specific "
                    "title, or when the user asks to rename it. Returns the "
                    "title as saved."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "note_id": {
                            "type": "integer",
                            "description": "Id of the note to rename.",
                        },
                        "title": {
                            "type": "string",
                            "description": "The note's new title.",
                        },
                    },
                    "required": ["note_id", "title"],
                },
                handler=self._rename_note,
            ),
        ]

    def as_toolset(self) -> Toolset:
        return Toolset(self.build_tools())

    # -- handlers ---------------------------------------------------------

    def _create_note(self, input: dict) -> dict:
        if self._user is None or getattr(self._user, "is_anonymous", False):
            return {"error": "a signed-in user is required to create a note"}
        try:
            title = normalize_title(input.get("title"))
        except ValueError as exc:
            return {"error": str(exc)}
        document_type = input.get("document_type")
        if document_type not in _CREATABLE_NOTE_TYPES:
            return {"error": "document_type must be PREREGISTRATION or GRANT"}
        try:
            note = self._note_creator(title, document_type)
        except Exception as exc:  # noqa: BLE001 - reported to the model
            logger.exception("create_note failed for user %s", self._user.id)
            return {"error": f"could not create the note: {exc}"}
        if self._note_ids is not None:
            self._note_ids.add(note.id)
        return {
            "note_id": note.id,
            "title": note.title,
            "document_type": note.document_type,
            "version_id": None,
            "created": True,
        }

    def _read_note(self, input: dict) -> dict:
        note = self.get_readable_note(input.get("note_id"))
        if note is None:
            return {"error": f"note {input.get('note_id')} not found or not accessible"}
        version_id = input.get("version_id")
        recovery = (
            f'Restart with read_note({{"note_id": {note.id}, "start_block": 0}}) '
            "and omit version_id or set it to null to fetch the latest version. "
            "Use the returned version_id for subsequent pages and edits; "
            "never guess version ids."
        )
        try:
            start = self._read_bound(input.get("start_block"), default=0, minimum=0)
            limit = self._read_bound(
                input.get("max_blocks"),
                default=MAX_BLOCKS_PER_READ,
                minimum=1,
                maximum=MAX_BLOCKS_PER_READ,
            )
            if version_id is not None and (
                isinstance(version_id, bool) or not isinstance(version_id, int)
            ):
                raise ValueError(f"read_note version_id must be an integer. {recovery}")
            return self._blocks.read(
                note, start=start, limit=limit, version_id=version_id
            )
        except VersionRequiredError:
            return {
                "error": (
                    "version_id is required when start_block is greater than 0; "
                    "pass the version_id from the first read_note response"
                )
            }
        except VersionNotFoundError:
            return {
                "error": (
                    f"version {version_id} not found for note {note.id}. {recovery}"
                )
            }
        except ValueError as exc:
            return {"error": str(exc)}

    @staticmethod
    def _read_bound(value, *, default: int, minimum: int, maximum: int | None = None):
        if value is None:
            return default
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("read_note bounds must be integers")
        if value < minimum or (maximum is not None and value > maximum):
            if maximum is None:
                raise ValueError(f"read_note bound must be at least {minimum}")
            raise ValueError(f"read_note bound must be between {minimum} and {maximum}")
        return value

    def _edit_note(self, input: dict) -> dict:
        note = self.get_readable_note(input.get("note_id"))
        if note is None:
            return {"error": f"note {input.get('note_id')} not found or not accessible"}

        permissions = note.permissions
        if not (
            permissions.has_admin_user(self._user)
            or permissions.has_editor_user(self._user)
        ):
            return {"error": f"no edit permission on note {note.id}"}

        expected = input.get("expected_version_id")
        try:
            version, block_count = self._blocks.edit(
                note,
                user=self._user,
                expected_version_id=expected,
                edits=input.get("edits"),
                created_via=NoteContent.CREATED_VIA_AGENT,
            )
        except InvalidBlockEditsError as exc:
            return {
                "error": f"{exc}. No edits were saved by this call. "
                "Correct the arguments and retry edit_note directly with "
                "the intended content and the same expected_version_id; "
                "edit_note is not available inside code_execution."
            }
        except StaleVersionError:
            # Read outside the lock; a newer version landing meanwhile is
            # caught by the next edit's check.
            current = self._read_note({"note_id": note.id})
            return {
                "error": (
                    f"stale version: note {note.id} changed since version "
                    f"{expected}; nothing was saved. `current` is the note as "
                    "it is now: re-apply your edit against its block indices "
                    "and version_id (continue reading with read_note if you "
                    "need blocks past this window)"
                ),
                "current": current,
            }
        except (ValueError, Note.DoesNotExist) as exc:
            return {"error": str(exc)}
        return {
            "note_id": note.id,
            "version_id": version.id,
            "saved": True,
            "block_count": block_count,
        }

    def _rename_note(self, input: dict) -> dict:
        note = self.get_readable_note(input.get("note_id"))
        if note is None:
            return {"error": f"note {input.get('note_id')} not found or not accessible"}

        permissions = note.permissions
        if not (
            permissions.has_admin_user(self._user)
            or permissions.has_editor_user(self._user)
        ):
            return {"error": f"no edit permission on note {note.id}"}

        try:
            title = self._blocks.rename(note, input.get("title"))
        except ValueError as exc:
            return {"error": str(exc)}
        return {"note_id": note.id, "title": title}

    # -- turn context -----------------------------------------------------

    def changed_notes_notice(self, messages: Iterable[Message]) -> str | None:
        """A note for the model naming notes changed since it last saw them.

        Scans ``messages`` (the conversation so far) for the last version and
        title of each note a note tool result showed, and compares them to
        the note as it is now. A rename adds no version, so titles are
        compared on their own. ``None`` when nothing it saw has changed.
        """
        versions, titles = _last_seen(messages)
        changed = []
        edited = False
        for note_id in dict.fromkeys([*versions, *titles]):
            note = self.get_readable_note(note_id)
            if note is None:
                continue
            if note_id in versions and note.latest_version_id != versions[note_id]:
                edited = True
                changed.append(
                    f"note {note_id} is now at version {note.latest_version_id} "
                    f"(you last saw version {versions[note_id]})"
                )
            if note_id in titles and note.title != titles[note_id]:
                changed.append(
                    f'note {note_id} is now titled "{note.title}" '
                    f'(you last saw "{titles[note_id]}")'
                )
        if not changed:
            return None
        guidance = (
            " It changed since you last read it, most likely because the "
            "user edited it, so your earlier reads of it are out of date. "
            "Call read_note before editing it and base the edit on that "
            "version."
            if edited
            else ""
        )
        return (
            "[Notice from the system, not the user: "
            + "; ".join(changed)
            + "."
            + guidance
            + "]"
        )

    def get_readable_note(self, note_id) -> Note | None:
        """The note, or None when it does not exist or ``user`` cannot view it."""
        if self._user is None or getattr(self._user, "is_anonymous", False):
            return None
        try:
            # Same visibility rule as NoteViewSet: soft-deleted notes (removed
            # unified document) do not exist as far as the tools are concerned.
            note = Note.objects.get(id=note_id, unified_document__is_removed=False)
        except Note.DoesNotExist, ValueError, TypeError:
            return None
        # Compare on the fetched id, not the raw input: the id is canonical
        # after the lookup, while the input may arrive as a string.
        if self._note_ids is not None and note.id not in self._note_ids:
            return None
        if not note.is_readable_by(self._user):
            return None
        return note


_NOTE_RESULT_TOOLS = frozenset({READ_NOTE, EDIT_NOTE, CREATE_NOTE, RENAME_NOTE})


def _last_seen(
    messages: Iterable[Message],
) -> tuple[dict[int, int | None], dict[int, str]]:
    """Note id -> the last version id, and the last title, that a note tool
    result showed the model."""
    versions: dict[int, int | None] = {}
    titles: dict[int, str] = {}
    for result in _note_results(messages):
        note_id = result.get("note_id")
        if not isinstance(note_id, int):
            continue
        if "version_id" in result:
            versions[note_id] = result["version_id"]
        if isinstance(result.get("title"), str):
            titles[note_id] = result["title"]
    return versions, titles


def _note_results(messages: Iterable[Message]) -> Iterator[dict]:
    """The note tool results the model saw, oldest first."""
    calls: set[str] = set()
    for message in messages:
        for block in message.content:
            if isinstance(block, ToolUseBlock) and block.name in _NOTE_RESULT_TOOLS:
                calls.add(block.id)
            elif (
                isinstance(block, ToolResultBlock)
                and block.tool_use_id in calls
                and isinstance(block.content, dict)
            ):
                yield block.content
                # A stale edit's error carries the current read.
                if isinstance(block.content.get("current"), dict):
                    yield block.content["current"]
