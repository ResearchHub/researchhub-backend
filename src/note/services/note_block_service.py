"""Read and edit a note's body as compact top-level blocks.

Reads return a bounded window of the note's top-level blocks in the compact
dialect of ``utils.prosemirror``, indexed by global position, from one
immutable version. Edits are block operations (see ``note_block_edits``)
against those indices. They are checked against the version they were made
on (optimistic concurrency) and saved as a new version, so prior content stays
in history.

Stored documents carry editor scaffolding (uuid block ids and a trailing empty
paragraph; see ``utils.prosemirror.editor_shape``) that readers don't see:
reads omit it, edits apply against the note without it, and every saved
version gets it back.

Callers check access first; the service acts on the note it is given.
"""

import logging

from django.db import transaction

from note.related_models.note_model import Note, NoteContent, parse_note_json
from note.services.note_block_edits import (
    BlockEdit,
    apply_block_edits,
    check_block_edits,
    parse_block_edits,
    parse_edit_blocks,
)
from note.services.note_content_service import NoteContentService
from note.services.note_events import notify_note_updated
from utils.prosemirror import (
    BLOCK_EDITOR,
    EDITOR_ID_ATTRS,
    compact_blocks,
    is_trailing_paragraph,
)

logger = logging.getLogger(__name__)

MAX_BLOCKS_PER_READ = 50
MAX_TITLE_CHARS = 255


class VersionRequiredError(Exception):
    """A read past the first block names no version, so pages could mix versions."""


class VersionNotFoundError(Exception):
    """The requested version isn't one of the note's."""


class InvalidBlockEditsError(Exception):
    """The edit operations or their blocks are malformed. Nothing was saved."""


class StaleVersionError(Exception):
    """The note changed since the version the edits were made on."""


class NotePublishedError(Exception):
    """The note is published, and the caller doesn't change published notes."""


def normalize_title(title) -> str:
    """Returns ``title`` with whitespace collapsed, or raises ``ValueError``."""
    if not isinstance(title, str) or not title.strip():
        raise ValueError("title must be a non-empty string")
    title = " ".join(title.split())
    if len(title) > MAX_TITLE_CHARS:
        raise ValueError(f"title must be at most {MAX_TITLE_CHARS} characters")
    return title


class NoteBlockService:
    def __init__(self, content_service: NoteContentService | None = None):
        self.content_service = content_service or NoteContentService()

    def read(
        self,
        note: Note,
        *,
        start: int = 0,
        limit: int = MAX_BLOCKS_PER_READ,
        version_id: int | None = None,
    ) -> dict:
        """
        Returns up to ``limit`` blocks from ``start`` of the version
        ``version_id``, or of the latest version. A note without content reads
        as ``blocks`` None.

        Raises ``VersionRequiredError`` or ``VersionNotFoundError`` for the
        version, and ``ValueError`` when the content can't be read or the
        window is out of range.
        """
        if start < 0:
            raise ValueError("start_block must be at least 0")
        if not 1 <= limit <= MAX_BLOCKS_PER_READ:
            raise ValueError(f"max_blocks must be between 1 and {MAX_BLOCKS_PER_READ}")
        version = self._version(note, version_id, start=start)
        doc = parse_note_json(version.json) if version else None
        if doc is None:
            blocks = None
        else:
            try:
                blocks = compact_blocks(BLOCK_EDITOR, doc, omit_attrs=EDITOR_ID_ATTRS)
                if blocks and is_trailing_paragraph(doc["content"][-1]):
                    blocks.pop()
            except ValueError as exc:
                # Stored content is expected to parse (pre-schema notes were
                # cleaned up), so surface the mismatch instead of hiding it.
                logger.warning("note %s content fails the editor schema", note.id)
                raise ValueError(
                    f"note {note.id} content could not be read: {exc}"
                ) from exc
        block_count = 0 if blocks is None else len(blocks)
        if start > block_count:
            raise ValueError(
                f"start_block {start} is out of range; note {note.id} has "
                f"{block_count} blocks"
            )
        end = min(start + limit, block_count)
        return {
            "note_id": note.id,
            "title": note.title,
            "version_id": version.id if version else None,
            "block_count": block_count,
            "start_block": start,
            "returned_block_count": end - start,
            "next_start_block": end if end < block_count else None,
            "blocks": (
                None
                if blocks is None
                else {str(index): blocks[index] for index in range(start, end)}
            ),
        }

    def edit(
        self,
        note: Note,
        *,
        user,
        expected_version_id: int | None,
        edits,
        created_via: str,
        allow_published: bool = True,
    ) -> tuple[NoteContent, int]:
        """
        Applies block ``edits`` to ``note`` as of ``expected_version_id`` and
        saves the result as a new version.

        Returns the version and its block count as ``read`` reports it. Raises
        ``InvalidBlockEditsError`` for malformed edits, ``StaleVersionError``
        when the note has a newer version, and ``ValueError`` when the edits
        don't fit the note. With ``allow_published`` false, raises
        ``NotePublishedError`` for a published note.
        """
        # Parse the operations and schema-validate their payload blocks
        # before taking any lock; neither depends on the stored document.
        try:
            parsed = parse_block_edits(edits)
            for index, edit in enumerate(parsed):
                if edit.blocks is not None:
                    edit.blocks = parse_edit_blocks(
                        BLOCK_EDITOR, edit.blocks, f"edits[{index}].blocks"
                    )
        except ValueError as exc:
            raise InvalidBlockEditsError(str(exc)) from exc

        with transaction.atomic():
            # The checks and the append are one atomic step; a concurrent edit
            # blocks here and then sees the new latest_version_id on entry.
            locked = self._lock(note, allow_published=allow_published)
            if locked.latest_version_id != expected_version_id:
                raise StaleVersionError
            return self._apply(locked, parsed, user=user, created_via=created_via)

    def rename(self, note: Note, title, *, allow_published: bool = True) -> str:
        """
        Retitles ``note`` and tells an open notebook. Returns the title as
        saved. Raises ``ValueError`` for an unusable title and, with
        ``allow_published`` false, ``NotePublishedError`` for a published note.
        """
        title = normalize_title(title)
        with transaction.atomic():
            locked = self._lock(note, allow_published=allow_published)
            # Like the note API, only a real rename is saved and broadcast.
            if locked.title == title:
                return title
            note.title = title
            note.save(update_fields=["title", "updated_date"])
        notify_note_updated(note)
        return title

    @staticmethod
    def _lock(note: Note, *, allow_published: bool) -> Note:
        """``note``'s row, locked until the caller's transaction ends.

        Publishing links a post to the row, so it either waits for this lock or
        is already visible to the check here.
        """
        locked = Note.objects.select_for_update().get(id=note.id)
        if not allow_published and hasattr(locked, "post"):
            raise NotePublishedError
        return locked

    @staticmethod
    def _version(note: Note, version_id: int | None, *, start: int):
        """One immutable version, required for continuation reads."""
        if version_id is None:
            if start > 0:
                raise VersionRequiredError
            return note.latest_version
        version = NoteContent.objects.filter(note_id=note.id, id=version_id).first()
        if version is None:
            raise VersionNotFoundError
        return version

    def _apply(
        self, locked: Note, edits: list[BlockEdit], *, user, created_via: str
    ) -> tuple[NoteContent, int]:
        """Saves ``edits`` applied to ``locked``'s latest version.

        Runs under the caller's row lock. Raises ``ValueError``.
        """
        stored = (
            parse_note_json(locked.latest_version.json)
            if locked.latest_version
            else None
        )
        base = stored.get("content") if stored else None
        base = base if isinstance(base, list) else []
        # Indices are the reader's, which never include the trailing
        # paragraph; the save puts it back.
        if base and is_trailing_paragraph(base[-1]):
            base = base[:-1]
        check_block_edits(edits, len(base))
        content = apply_block_edits(base, edits)
        if not content:
            raise ValueError(
                "these edits would leave the note empty; "
                "a note needs at least one block"
            )
        document = {"type": "doc", "content": content}
        version = self.content_service.create_version(
            locked,
            document,
            created_by=user,
            created_via=created_via,
            # The verified expected version is the base this edit was
            # applied against.
            parent_version_id=locked.latest_version_id,
        )
        saved = parse_note_json(version.json)["content"]
        block_count = len(saved) - (1 if is_trailing_paragraph(saved[-1]) else 0)
        return version, block_count
