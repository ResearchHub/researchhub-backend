from rest_framework import serializers


class NoteHistoryAuthorSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    first_name = serializers.CharField()
    last_name = serializers.CharField()


class NoteHistoryEntrySerializer(serializers.Serializer):
    """One ``NoteHistoryEntry``: ``id`` is the version a restore brings back."""

    id = serializers.IntegerField(source="version_id")
    created_date = serializers.DateTimeField()
    created_via = serializers.CharField(allow_null=True)
    created_by = NoteHistoryAuthorSerializer(allow_null=True)
    first_created_date = serializers.DateTimeField()
    version_count = serializers.IntegerField()
    restored_from = serializers.SerializerMethodField()

    def get_restored_from(self, entry) -> dict | None:
        if entry.restored_from_id is None:
            return None
        return {
            "id": entry.restored_from_id,
            "created_date": serializers.DateTimeField().to_representation(
                entry.restored_from_date
            )
            if entry.restored_from_date
            else None,
        }
