import logging

from rest_framework.serializers import (
    ChoiceField,
    EmailField,
    IntegerField,
    ModelSerializer,
    Serializer,
    SerializerMethodField,
    ValidationError,
)

from researchhub.serializers import DynamicModelFieldSerializer
from researchhub_access_group.constants import (
    ASSISTANT_EDITOR,
    ASSOCIATE_EDITOR,
    SENIOR_EDITOR,
)
from researchhub_access_group.serializers import DynamicPermissionSerializer

from .models import Hub

logger = logging.getLogger(__name__)


class SimpleHubSerializer(ModelSerializer):
    editor_permission_groups = SerializerMethodField()

    class Meta:
        fields = [
            "editor_permission_groups",
            "hub_image",
            "id",
            "is_locked",
            "is_removed",
            "name",
            "slug",
            "namespace",
        ]
        read_only_fields = ["editor_permission_groups"]
        model = Hub

    def get_editor_permission_groups(self, hub_instance):
        context = self.context
        __context_fields = context.get("hub_shs_get_editor_permission_groups", {})
        context["rag_dps_get_user"] = {
            "_include_fields": [
                "author_profile",
                "id",
            ]
        }

        editor_groups = hub_instance.editor_permission_groups
        return DynamicPermissionSerializer(
            editor_groups,
            _exclude_fields=["source"],
            context=context,
            many=True,
            **__context_fields,
        ).data


class HubSerializer(ModelSerializer):
    editor_permission_groups = SerializerMethodField()
    category = SerializerMethodField()

    class Meta:
        fields = [
            "category",
            "description",
            "discussion_count",
            "editor_permission_groups",
            "hub_image",
            "id",
            "is_locked",
            "is_removed",
            "name",
            "paper_count",
            "slug",
            "subscriber_count",
            "namespace",
        ]
        read_only_fields = ["editor_permission_groups", "category"]
        model = Hub

    def get_category(self, obj):
        # Check if we have category mapping in context
        hub_category_mapping = self.context.get("hub_category_mapping", {})
        if hub_category_mapping and obj.slug in hub_category_mapping:
            return hub_category_mapping[obj.slug]
        return None

    def get_editor_permission_groups(self, hub_instance):
        context = self.context
        __context_fields = context.get("hub_shs_get_editor_permission_groups", {})
        editor_groups = hub_instance.editor_permission_groups
        return DynamicPermissionSerializer(
            editor_groups,
            **__context_fields,
            context=context,
            many=True,
        ).data


class DynamicHubSerializer(DynamicModelFieldSerializer):
    editor_permission_groups = SerializerMethodField()

    class Meta:
        model = Hub
        fields = "__all__"

    def get_editor_permission_groups(self, hub_instance):
        context = self.context
        __context_fields = context.get("hub_dhs_get_editor_permission_groups", {})
        editor_groups = hub_instance.editor_permission_groups
        return DynamicPermissionSerializer(
            editor_groups,
            **__context_fields,
            context=context,
            many=True,
        ).data


class DeleteEditorSerializer(Serializer):
    editor_email = EmailField()
    selected_hub_id = IntegerField(min_value=1)


class CreateEditorSerializer(DeleteEditorSerializer):
    editor_type = ChoiceField(
        choices=(ASSISTANT_EDITOR, ASSOCIATE_EDITOR, SENIOR_EDITOR)
    )

    def validate_selected_hub_id(self, value):
        if not Hub.objects.filter(id=value, is_removed=False).exists():
            raise ValidationError("Hub not found.")
        return value
