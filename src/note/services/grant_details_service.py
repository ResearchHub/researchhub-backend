"""Read and fill the Details form (``GrantSettings``) of an RFP draft.

For callers outside the web form, such as the notebook agent. Arguments, and
the validation messages that name them, are ``amount``, ``organization``,
``description``, ``contact_user_ids`` and ``application_visibility``; a null
argument means "not supplied", since models pad optional arguments with nulls.

Callers check access first. Nothing here publishes: the live ``Grant`` is
created when the user publishes.
"""

from django.db import transaction

from note.models import GrantSettings, Note
from note.serializers.note_serializer import GrantSettingsSerializer
from note.services.note_draft_service import save_grant_settings
from note.services.note_events import notify_note_updated
from purchase.models import Grant
from purchase.related_models.constants.currency import USD
from researchhub_document.related_models.constants.document_type import GRANT

NOT_RFP_NOTE = "Only RFP notes have RFP details."
NOTE_PUBLISHED = "Published notes cannot change RFP details."
MAX_DESCRIPTION_CHARS = 4000
VISIBILITY_CHOICES = tuple(value for value, _ in Grant.APPLICATION_VISIBILITY_CHOICES)
# Argument -> the field the note API's serializer validates it as.
_DETAIL_FIELDS = {
    "amount": "amount",
    "organization": "organization",
    "description": "description",
    "contact_user_ids": "contact_ids",
    "application_visibility": "application_visibility",
}
_DETAIL_ARGS = {field: arg for arg, field in _DETAIL_FIELDS.items()}


class DraftDetailsError(Exception):
    """A Details write that is invalid or that the note's state doesn't allow."""


class DetailsPublishedError(DraftDetailsError):
    """The RFP is published, so its Details can no longer change."""


def read_grant_details(note: Note, user) -> dict:
    """
    Returns the RFP's terms, plus `current_user`, which names ``user`` as a
    contact, and `missing`, what publishing still needs. Once the RFP is
    published, they are the live terms and nothing is missing.
    """
    post = getattr(note, "post", None)
    if post is not None:
        # Publishing does not sync the draft form, so it is stale from here on.
        settings = post.unified_document.grants.first()
    else:
        settings = getattr(note, "grant_settings", None)
    # An unsaved row stands in for terms nobody has filled in.
    settings = settings or GrantSettings()
    contacts = settings.contacts.all() if settings.pk else []
    details = {
        "note_id": note.id,
        "published": post is not None,
        "amount": None if settings.amount is None else str(settings.amount),
        "currency": settings.currency or USD,
        "organization": settings.organization or "",
        "description": settings.description[:MAX_DESCRIPTION_CHARS],
        "application_visibility": settings.application_visibility or None,
        "contacts": [_user_ref(contact) for contact in contacts],
        "current_user": _user_ref(user),
        "missing": [] if post is not None else _missing(note, settings, contacts),
    }
    if len(settings.description) > MAX_DESCRIPTION_CHARS:
        details["description_is_truncated"] = True
    return details


def update_grant_details(note: Note, user, args: dict) -> dict:
    """
    Saves the Details fields that ``args`` supplies, tells an open notebook,
    and returns the Details as ``read_grant_details`` does.
    Raises ``DraftDetailsError`` for invalid values or a note that isn't an
    RFP, and its subclass ``DetailsPublishedError`` for a published one.
    """
    serializer = GrantSettingsSerializer(data=_details_payload(args), partial=True)
    if not serializer.is_valid():
        raise DraftDetailsError(_validation_message(serializer.errors))
    values = serializer.validated_data
    # The draft form stores any amount; publishing needs a positive one.
    if "amount" in values and values["amount"] <= 0:
        raise DraftDetailsError("amount must be greater than 0")

    with transaction.atomic():
        # Publishing inserts a post that references this row, so it waits here.
        locked = Note.objects.select_for_update().get(id=note.id)
        if hasattr(locked, "post"):
            raise DetailsPublishedError(NOTE_PUBLISHED)
        if locked.document_type != GRANT:
            raise DraftDetailsError(NOT_RFP_NOTE)
        save_grant_settings(note, values)
        note.save(update_fields=["updated_date"])
    notify_note_updated(note)
    return read_grant_details(note, user)


def _missing(note: Note, settings: GrantSettings, contacts) -> list[str]:
    """What the publishing form requires and the draft lacks, by argument name.

    ``cover_image`` isn't a Details argument: the cover is set in the editor
    or by the notebook chat's cover tool.
    """
    missing = []
    if settings.amount is None or settings.amount <= 0:
        missing.append("amount")
    if not settings.description.strip():
        missing.append("description")
    if not contacts:
        missing.append("contact_user_ids")
    if not note.preview_img:
        missing.append("cover_image")
    return missing


def _user_ref(user) -> dict:
    name = f"{user.first_name or ''} {user.last_name or ''}".strip()
    return {"user_id": user.id, "name": name}


def _details_payload(args: dict) -> dict:
    """The note API payload for the Details fields ``args`` supplies."""
    payload = {
        field: args[arg]
        for arg, field in _DETAIL_FIELDS.items()
        if args.get(arg) is not None
    }
    if not payload:
        raise DraftDetailsError(
            "pass at least one Details field to update: " + ", ".join(_DETAIL_FIELDS)
        )

    if "amount" in payload:
        payload["currency"] = USD

    description = payload.get("description")
    if isinstance(description, str) and len(description) > MAX_DESCRIPTION_CHARS:
        raise DraftDetailsError(
            f"description must be at most {MAX_DESCRIPTION_CHARS} "
            "characters; put the full call in the note body"
        )

    if "application_visibility" in payload:
        visibility = payload["application_visibility"]
        if isinstance(visibility, str):
            visibility = visibility.strip().upper()
        # The field itself accepts a blank, which would unset the choice.
        if visibility not in VISIBILITY_CHOICES:
            raise DraftDetailsError(
                "application_visibility must be one of " + ", ".join(VISIBILITY_CHOICES)
            )
        payload["application_visibility"] = visibility

    if "contact_ids" in payload:
        payload["contact_ids"] = _parse_user_ids(payload["contact_ids"])
    return payload


def _parse_user_ids(raw_ids) -> list[int]:
    """Whole-number user ids in the order given, without repeats.

    A pk lookup would coerce 1.9 to 1, so only integers and digit strings pass.
    """
    error = DraftDetailsError("contact_user_ids must be a list of ResearchHub user ids")
    if not isinstance(raw_ids, list):
        raise error
    user_ids = []
    for raw_id in raw_ids:
        if isinstance(raw_id, int) and not isinstance(raw_id, bool):
            user_ids.append(raw_id)
        elif (
            isinstance(raw_id, str)
            and raw_id.strip().isascii()
            and raw_id.strip().isdigit()
        ):
            user_ids.append(int(raw_id.strip()))
        else:
            raise error
    return list(dict.fromkeys(user_ids))


def _validation_message(errors: dict) -> str:
    """Serializer errors as one line, named by argument."""
    return "; ".join(
        f"{_DETAIL_ARGS.get(field, field)}: "
        + " ".join(str(message) for message in messages)
        for field, messages in errors.items()
    )
