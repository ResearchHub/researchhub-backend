from django.conf import settings
from rest_framework import serializers

from note.models import Note
from note.services.note_block_service import MAX_BLOCKS_PER_READ, normalize_title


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


class NoteDraftSerializer(serializers.ModelSerializer):
    """Serializer for RFP drafts created by connected apps."""

    published = serializers.SerializerMethodField()
    url = serializers.SerializerMethodField()
    rfp = serializers.SerializerMethodField()

    class Meta:
        model = Note
        fields = [
            "id",
            "title",
            "published",
            "url",
            "rfp",
            "created_date",
            "updated_date",
        ]

    def get_published(self, note: Note) -> bool:
        return is_published(note)

    def get_url(self, note: Note) -> str:
        return draft_url(note)

    def get_rfp(self, note: Note) -> dict | None:
        return live_rfp(note)


class DraftTitleSerializer(serializers.Serializer):
    """Serializer for the title of an RFP draft."""

    title = serializers.CharField()

    def validate_title(self, value: str) -> str:
        try:
            return normalize_title(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc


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
    """Serializer for edits to an RFP draft."""

    # Required but nullable: a draft without content has no version yet.
    expected_version_id = serializers.IntegerField(allow_null=True)
    edits = serializers.JSONField()
