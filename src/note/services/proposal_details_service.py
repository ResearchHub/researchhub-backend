"""Read and fill the details of a proposal draft: the RFP it applies to, its
funding goal and its visibility.

For delegated callers such as the draft API. Arguments, and the validation
messages that name them, are ``rfp_id``, ``funding_goal`` and ``visibility``;
a null argument means "not supplied", since models pad optional arguments
with nulls.

Callers check access first. Nothing here submits the proposal: publishing it
in the web app creates the application to the RFP.
"""

from django.db import transaction

from note.models import Note
from note.serializers.note_serializer import PreregistrationSettingsSerializer
from note.services.grant_selection_service import (
    GrantSelectionError,
    select_grant,
    selectable_grants,
    validate_selection,
)
from note.services.note_draft_service import save_note_draft_details
from note.services.note_events import notify_note_updated
from purchase.models import Grant
from purchase.related_models.constants.currency import USD
from researchhub_document.related_models.constants.document_type import (
    PREREGISTRATION,
)

NOT_PROPOSAL_NOTE = "Only proposal notes have proposal details."
NOTE_PUBLISHED = "Submitted proposals cannot change their details."
# The publish request refuses shorter titles.
MIN_TITLE_LENGTH = 20
DETAIL_ARGS = ("rfp_id", "funding_goal", "visibility")
VISIBILITIES = {"public": True, "private": False}
# Field -> the argument that the field's validation messages name.
_SETTINGS_ARGS = {"goal_amount": "funding_goal", "is_public": "visibility"}


class ProposalDetailsError(Exception):
    """A details write that is invalid or that the note's state doesn't allow."""


class ProposalPublishedError(ProposalDetailsError):
    """The proposal is submitted, so its details can no longer change."""


def find_rfp(user, rfp_id: int) -> Grant:
    """
    The RFP that ``user`` can apply to as ``rfp_id``. Raises
    ``ProposalDetailsError`` when they can't see it or it no longer accepts
    applications.
    """
    # Delegated access never gets the moderator and editor powers that would
    # reveal RFPs awaiting moderation.
    grant = selectable_grants(user, privileged=False).filter(id=rfp_id).first()
    if grant is None:
        raise ProposalDetailsError(f"no RFP you can see has rfp_id {rfp_id}")
    try:
        validate_selection(document_type=PREREGISTRATION, grant=grant)
    except GrantSelectionError as exc:
        raise ProposalDetailsError(
            f"RFP {rfp_id} no longer accepts applications"
        ) from exc
    return grant


def rfp_reference(grant: Grant | None) -> dict | None:
    """The RFP's id, its title, and the post that its page is at."""
    if grant is None:
        return None
    # Iterating uses a prefetch of the posts, which `first()` would bypass.
    post = next(iter(grant.unified_document.posts.all()), None)
    return {
        "id": grant.id,
        "title": post.title if post else None,
        "post_id": post.id if post else None,
        "slug": post.slug if post else None,
    }


def read_proposal_details(note: Note) -> dict:
    """
    Returns the RFP the proposal applies to with the terms that constrain it,
    the funding goal, the visibility, and `missing`, what submitting still
    needs. Once the proposal is submitted, they are its live values and
    nothing is missing.
    """
    grant = note.selected_grant
    post = getattr(note, "post", None)
    settings = getattr(note, "preregistration_settings", None)
    if post is not None:
        # Publishing does not sync the draft form, so it is stale from here on.
        fundraise = post.unified_document.fundraises.first()
        goal = fundraise.goal_amount if fundraise else None
        is_public = post.unified_document.is_public
    else:
        goal = settings.goal_amount if settings else None
        is_public = settings.is_public if settings else None
    return {
        "note_id": note.id,
        "published": post is not None,
        "applies_to": _rfp_terms(grant),
        "funding_goal": None if goal is None else str(goal),
        "visibility": _visibility_name(is_public),
        "missing": [] if post is not None else _missing(note, grant, goal),
    }


def update_proposal_details(note: Note, user, args: dict) -> dict:
    """
    Saves the details that ``args`` supplies, tells an open notebook, and
    returns the details as ``read_proposal_details`` does. Raises
    ``ProposalDetailsError`` for invalid values or a note that isn't a
    proposal, and its subclass ``ProposalPublishedError`` for a submitted one.

    Switching the RFP clears a saved funding goal or visibility that the new
    RFP rules out, as it would refuse them if supplied with the switch. There
    is no other way to clear them, and a cleared visibility leaves the choice
    to the RFP's rule.
    """
    if all(args.get(arg) is None for arg in DETAIL_ARGS):
        raise ProposalDetailsError(
            "pass at least one detail to update: " + ", ".join(DETAIL_ARGS)
        )
    new_grant = None if args.get("rfp_id") is None else _rfp(user, args["rfp_id"])
    settings = _settings_values(args)

    with transaction.atomic():
        # Publishing inserts a post that references this row, so it waits here.
        locked = Note.objects.select_for_update().get(id=note.id)
        if hasattr(locked, "post"):
            raise ProposalPublishedError(NOTE_PUBLISHED)
        if locked.document_type != PREREGISTRATION:
            raise ProposalDetailsError(NOT_PROPOSAL_NOTE)
        _check_against_rfp(settings, new_grant or locked.selected_grant)
        if new_grant is not None:
            select_grant(note=locked, grant=new_grant)
            settings = {**_ruled_out(locked, new_grant), **settings}
        if settings:
            save_note_draft_details(
                locked,
                authors=None,
                grant_settings=None,
                preregistration_settings=settings,
            )
        locked.save(update_fields=["updated_date"])
    notify_note_updated(locked)
    return read_proposal_details(locked)


def _rfp(user, rfp_id) -> Grant:
    if isinstance(rfp_id, bool) or not isinstance(rfp_id, int):
        raise ProposalDetailsError("rfp_id must be the id of an RFP")
    return find_rfp(user, rfp_id)


def _settings_values(args: dict) -> dict:
    """The ``PreregistrationSettings`` values for the supplied details."""
    payload = {}
    if args.get("funding_goal") is not None:
        payload["goal_amount"] = args["funding_goal"]
        payload["goal_currency"] = USD
    if args.get("visibility") is not None:
        visibility = args["visibility"]
        if isinstance(visibility, str):
            visibility = visibility.strip().lower()
        if visibility not in VISIBILITIES:
            raise ProposalDetailsError(
                "visibility must be one of " + ", ".join(VISIBILITIES)
            )
        payload["is_public"] = VISIBILITIES[visibility]
    if not payload:
        return {}

    serializer = PreregistrationSettingsSerializer(data=payload, partial=True)
    if not serializer.is_valid():
        raise ProposalDetailsError(_validation_message(serializer.errors))
    values = serializer.validated_data
    if "goal_amount" in values and values["goal_amount"] <= 0:
        raise ProposalDetailsError("funding_goal must be greater than 0")
    return values


def _check_against_rfp(values: dict, grant: Grant | None) -> None:
    """Refuse values that the RFP's terms rule out."""
    if grant is None:
        return
    if "goal_amount" in values and grant.funding_mechanism == Grant.AWARD:
        raise ProposalDetailsError(
            f"RFP {grant.id} is an award: its funder pays proposals directly, "
            "so a proposal to it has no funding_goal"
        )
    required = _required_visibility(grant)
    if "is_public" in values and required not in (None, values["is_public"]):
        raise ProposalDetailsError(
            f"RFP {grant.id} requires {_visibility_name(required)} proposals"
        )


def _ruled_out(note: Note, grant: Grant) -> dict:
    """Settings that clear the saved values ``grant`` rules out."""
    saved = getattr(note, "preregistration_settings", None)
    if saved is None:
        return {}
    cleared = {}
    if grant.funding_mechanism == Grant.AWARD and saved.goal_amount is not None:
        cleared["goal_amount"] = None
    required = _required_visibility(grant)
    if saved.is_public is not None and required not in (None, saved.is_public):
        cleared["is_public"] = None
    return cleared


def _required_visibility(grant: Grant) -> bool | None:
    """Whether the RFP requires public proposals; None if applicants choose."""
    return {
        Grant.APPLICATION_VISIBILITY_PRIVATE: False,
        Grant.APPLICATION_VISIBILITY_PUBLIC: True,
    }.get(grant.application_visibility)


def _rfp_terms(grant: Grant | None) -> dict | None:
    """The RFP's reference with the terms that constrain a proposal to it."""
    if grant is None:
        return None
    return {
        **rfp_reference(grant),
        "funding_mechanism": grant.funding_mechanism,
        "application_visibility": grant.application_visibility,
        "accepts_applications": grant.is_active(),
    }


def _missing(note: Note, grant: Grant | None, goal) -> list[str]:
    """What submitting requires and the draft lacks, by argument name.

    ``title`` is the draft's name, and ``cover_image`` is set in the editor.
    """
    missing = []
    if len(note.title) < MIN_TITLE_LENGTH:
        missing.append("title")
    if grant is None or not grant.is_active():
        missing.append("rfp_id")
    is_award = grant is not None and grant.funding_mechanism == Grant.AWARD
    if not is_award and (goal is None or goal <= 0):
        missing.append("funding_goal")
    if not note.preview_img:
        missing.append("cover_image")
    return missing


def _visibility_name(is_public: bool | None) -> str | None:
    if is_public is None:
        return None
    return "public" if is_public else "private"


def _validation_message(errors: dict) -> str:
    """Serializer errors as one line, named by argument."""
    return "; ".join(
        f"{_SETTINGS_ARGS.get(field, field)}: "
        + " ".join(str(message) for message in messages)
        for field, messages in errors.items()
    )
