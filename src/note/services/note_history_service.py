"""A note's version history, as people would want to browse it.

The editor autosaves a couple of seconds after every pause in typing, so a
note collects a version per burst of typing. Listing those one by one would
bury the versions worth going back to (the assistant's edits) under hundreds
of near-identical saves, so a run of saves by the same person through the
editor folds into one entry: the last version of the run, which is what the
note looked like when they stopped.

A restore (an editor save derived from a version other than the one before
it) always starts an entry of its own, so the note as it was just before the
restore stays in the list, ready to restore back to.
"""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from django.db.models import Q

from note.related_models.note_model import Note, NoteContent
from user.models import User

# Editor saves further apart than this start a new entry, even with nothing
# else written in between.
EDITOR_SESSION_GAP = timedelta(minutes=10)
# Newest entries returned. Older history stays stored, just not listed.
MAX_ENTRIES = 200


@dataclass(frozen=True)
class NoteHistoryEntry:
    # The version a restore would bring back: the last one of the run.
    version_id: int
    created_date: datetime
    created_via: str | None
    created_by_id: int | None
    # When the run began, and how many saves it folds together.
    first_created_date: datetime
    version_count: int
    # The earlier version the run began by restoring, if it did.
    restored_from_id: int | None = None
    restored_from_date: datetime | None = None
    # Who wrote it; filled in once the entries are built.
    created_by: User | None = None


def _is_restore(version: dict, previous_id: int | None) -> bool:
    """Whether ``version`` set the note back to an earlier version."""
    parent_id = version["parent_version_id"]
    return (
        version["created_via"] == NoteContent.CREATED_VIA_EDITOR
        and parent_id is not None
        and parent_id != previous_id
    )


def _folds_into(entry: NoteHistoryEntry, version: dict, is_restore: bool) -> bool:
    """Whether ``version`` continues the editor run that ``entry`` ends."""
    is_editor = version["created_via"] in (NoteContent.CREATED_VIA_EDITOR, None)
    return (
        is_editor
        and not is_restore
        and entry.created_via == version["created_via"]
        and entry.created_by_id == version["created_by_id"]
        and version["created_date"] - entry.created_date <= EDITOR_SESSION_GAP
    )


def note_history(note: Note, max_entries: int = MAX_ENTRIES) -> list[NoteHistoryEntry]:
    """``note``'s versions folded into history entries, newest first.

    Versions with no document (rows holding only a plain-text seed) are
    skipped: there is nothing to look at or restore.
    """
    has_document = Q(json__isnull=False) | (Q(src__isnull=False) & ~Q(src=""))
    versions = (
        NoteContent.objects.filter(has_document, note=note)
        .order_by("created_date", "id")
        .values(
            "id", "created_date", "created_via", "created_by_id", "parent_version_id"
        )
    )
    entries: list[NoteHistoryEntry] = []
    dates: dict[int, datetime] = {}
    previous_id = None
    for version in versions.iterator():
        is_restore = _is_restore(version, previous_id)
        previous_id = version["id"]
        dates[version["id"]] = version["created_date"]
        if entries and _folds_into(entries[-1], version, is_restore):
            previous = entries[-1]
            entries[-1] = replace(
                previous,
                version_id=version["id"],
                created_date=version["created_date"],
                version_count=previous.version_count + 1,
            )
            continue
        restored_from_id = version["parent_version_id"] if is_restore else None
        entries.append(
            NoteHistoryEntry(
                version_id=version["id"],
                created_date=version["created_date"],
                created_via=version["created_via"],
                created_by_id=version["created_by_id"],
                first_created_date=version["created_date"],
                version_count=1,
                restored_from_id=restored_from_id,
                restored_from_date=dates.get(restored_from_id),
            )
        )
    listed = entries[-max_entries:]
    author_ids = {entry.created_by_id for entry in listed} - {None}
    authors = User.objects.only("id", "first_name", "last_name").in_bulk(author_ids)
    return [
        replace(entry, created_by=authors.get(entry.created_by_id))
        for entry in reversed(listed)
    ]
