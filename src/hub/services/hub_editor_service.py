import logging

from django.contrib.admin.models import ADDITION, CHANGE, DELETION, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.db import transaction

from hub.models import Hub
from researchhub_access_group.constants import (
    ASSISTANT_EDITOR,
    ASSOCIATE_EDITOR,
    SENIOR_EDITOR,
)
from researchhub_access_group.models import Permission
from user.models import User

logger = logging.getLogger(__name__)

EDITOR_TYPES = (ASSISTANT_EDITOR, ASSOCIATE_EDITOR, SENIOR_EDITOR)


class HubEditorService:
    """Grants and revokes hub editor roles, and records who did it."""

    def grant(
        self, actor: User, target: User, hub: Hub, editor_type: str
    ) -> Permission:
        if editor_type not in EDITOR_TYPES:
            raise ValueError(f"Invalid editor type: {editor_type}")

        with transaction.atomic():
            existing = list(
                self._editor_permissions(target, hub.id)
                .select_for_update()
                .order_by("id")
            )
            if existing:
                # Keep a single editor row per user and hub.
                permission = existing[0]
                previous_type = permission.access_type
                for duplicate in existing[1:]:
                    duplicate.delete()
                if previous_type != editor_type:
                    permission.access_type = editor_type
                    permission.save(update_fields=["access_type", "updated_date"])
            else:
                previous_type = None
                permission = Permission.objects.create(
                    access_type=editor_type,
                    content_type=ContentType.objects.get_for_model(Hub),
                    object_id=hub.id,
                    user=target,
                )

            if previous_type is None:
                self._record(
                    actor,
                    target,
                    ADDITION,
                    f"Granted {editor_type} on hub {hub.id} ({hub.name})",
                )
            elif previous_type != editor_type:
                self._record(
                    actor,
                    target,
                    CHANGE,
                    f"Changed editor role on hub {hub.id} ({hub.name}) "
                    f"from {previous_type} to {editor_type}",
                )

        return permission

    def revoke(self, actor: User, target: User, hub_id: int) -> int:
        with transaction.atomic():
            permissions = self._editor_permissions(target, hub_id)
            removed_types = sorted(
                set(permissions.values_list("access_type", flat=True))
            )
            deleted, _ = permissions.delete()
            if deleted:
                self._record(
                    actor,
                    target,
                    DELETION,
                    f"Removed {', '.join(removed_types)} on hub {hub_id}",
                )
        return deleted

    def _editor_permissions(self, target: User, hub_id: int):
        return Permission.objects.filter(
            access_type__in=EDITOR_TYPES,
            content_type=ContentType.objects.get_for_model(Hub),
            object_id=hub_id,
            user=target,
        )

    def _record(self, actor: User, target: User, action_flag: int, message: str):
        LogEntry.objects.create(
            user=actor,
            content_type=ContentType.objects.get_for_model(User),
            object_id=str(target.id),
            object_repr=str(target.email)[:200],
            action_flag=action_flag,
            change_message=message,
        )
        logger.info(
            "Hub editor change by user %s for user %s: %s",
            actor.id,
            target.id,
            message,
        )
