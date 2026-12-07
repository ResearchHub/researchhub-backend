from django.conf import settings
from rest_framework import serializers

from note.models import Note
from note.services.grant_selection_service import (
    GrantSelectionError,
    selectable_grants,
    validate_selection,
)
from note.services.note_block_service import MAX_BLOCKS_PER_READ, normalize_title
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
)

RFP = "rfp"
PROPOSAL = "proposal"
# The kinds of draft the API serves, by the document type of their note.
DRAFT_TYPES = {RFP: GRANT, PROPOSAL: PREREGISTRATION}


def draft_type(note: Note) -> str:
    return RFP if note.document_type == GRANT else PROPOSAL


def draft_url(note: Note) -> str:
    """Where the user opens the draft on ResearchHub."""
    return f"{settings.BASE_FRONTEND_URL}/workspace?note={note.id}"


def is_published(note: Note) -> bool:
    return hasattr(note, "post")


def live_rfp(note: Note) -> dict | None:
    """
    The RFP a published draft went live as, or None before publishing: its
    id, which the activity feed filters by, its status, which shows whether it
    awaits moderation, and the post that its page is at.
    """
    post = getattr(note, "post", None)
    if post is None:
        return None
    # Iterating uses a prefetch of the grants, which `first()` would bypass.
    grant = next(iter(post.unified_document.grants.all()), None)
    if grant is None:
        return None
    return {
        "id": grant.id,
        "status": grant.status,
        "post_id": post.id,
        "slug": post.slug,
    }


def applies_to(note: Note) -> dict | None:
    """
    The RFP a proposal draft applies to, or None: its id, title and the post
    that its page is at. Submitting the proposal applies to this RFP.
    """
    grant = note.selected_grant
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


def live_proposal(note: Note) -> dict | None:
    """
    The proposal a submitted proposal draft became, or None before
    submitting: its post, and its moderation status, which is PENDING until a
    moderator approves an untrusted author's proposal.
    """
    post = getattr(note, "post", None)
    if post is None or note.document_type != PREREGISTRATION:
        return None
    return {
        "post_id": post.id,
        "slug": post.slug,
        "status": post.unified_document.status,
    }


class NoteDraftSerializer(serializers.ModelSerializer):
    """Serializer for the RFP and proposal drafts of connected apps."""

    type = serializers.SerializerMethodField()
    published = serializers.SerializerMethodField()
    url = serializers.SerializerMethodField()
    rfp = serializers.SerializerMethodField()
    applies_to = serializers.SerializerMethodField()
    proposal = serializers.SerializerMethodField()

    class Meta:
        model = Note
        fields = [
            "id",
            "type",
            "title",
            "published",
            "url",
            "rfp",
            "applies_to",
            "proposal",
            "created_date",
            "updated_date",
        ]

    def get_type(self, note: Note) -> str:
        return draft_type(note)

    def get_published(self, note: Note) -> bool:
        return is_published(note)

    def get_url(self, note: Note) -> str:
        return draft_url(note)

    def get_rfp(self, note: Note) -> dict | None:
        return live_rfp(note)

    def get_applies_to(self, note: Note) -> dict | None:
        return applies_to(note)

    def get_proposal(self, note: Note) -> dict | None:
        return live_proposal(note)


class DraftTitleSerializer(serializers.Serializer):
    """Serializer for the title of a draft."""

    title = serializers.CharField()

    def validate_title(self, value: str) -> str:
        try:
            return normalize_title(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc


class DraftCreateSerializer(DraftTitleSerializer):
    """
    Serializer for a new draft: an RFP, or a proposal that applies to an RFP.
    Valid data names the RFP as ``grant``. Needs the requesting ``user`` in the
    context.
    """

    type = serializers.ChoiceField(choices=list(DRAFT_TYPES), default=RFP)
    rfp_id = serializers.IntegerField(required=False)

    def validate(self, attrs: dict) -> dict:
        rfp_id = attrs.pop("rfp_id", None)
        if attrs["type"] == RFP:
            if rfp_id is not None:
                raise serializers.ValidationError(
                    {"rfp_id": "only proposal drafts apply to an RFP"}
                )
            return attrs
        if rfp_id is None:
            raise serializers.ValidationError(
                {"rfp_id": "a proposal draft needs the rfp_id of the RFP it applies to"}
            )
        attrs["grant"] = _selectable_grant(self.context["user"], rfp_id)
        return attrs


class DraftListSerializer(serializers.Serializer):
    """
    Serializer for the query parameters of the draft list. It lists RFP
    drafts by default, as it did before proposal drafts, so that clients built
    for RFP drafts don't list proposals as RFPs.
    """

    type = serializers.ChoiceField(choices=[*DRAFT_TYPES, "all"], default=RFP)


class DraftReadSerializer(serializers.Serializer):
    """
    Serializer for the query parameters of a block read; ``version_id`` pins
    continuation reads.
    """

    start_block = serializers.IntegerField(min_value=0, default=0)
    max_blocks = serializers.IntegerField(
        min_value=1, max_value=MAX_BLOCKS_PER_READ, default=MAX_BLOCKS_PER_READ
    )
    version_id = serializers.IntegerField(required=False)


class DraftEditSerializer(serializers.Serializer):
    """Serializer for edits to a draft."""

    # Required but nullable: a draft without content has no version yet.
    expected_version_id = serializers.IntegerField(allow_null=True)
    edits = serializers.JSONField()


def _selectable_grant(user, rfp_id: int):
    """The RFP ``user`` may apply to as ``rfp_id``, or a validation error."""
    # Delegated access never gets the moderator and editor powers that would
    # reveal RFPs awaiting moderation.
    grant = selectable_grants(user, privileged=False).filter(id=rfp_id).first()
    if grant is None:
        raise serializers.ValidationError(
            {"rfp_id": f"{rfp_id} isn't the rfp_id of an RFP you can see"}
        )
    try:
        validate_selection(document_type=PREREGISTRATION, grant=grant)
    except GrantSelectionError as exc:
        raise serializers.ValidationError(
            {"rfp_id": f"RFP {rfp_id} no longer accepts applications"}
        ) from exc
    return grant
