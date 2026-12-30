from django.contrib.admin.models import LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from rest_framework import status
from rest_framework.test import APITestCase

from hub.models import Hub
from hub.tests.helpers import create_hub
from researchhub_access_group.constants import (
    ADMIN,
    ASSISTANT_EDITOR,
    ASSOCIATE_EDITOR,
    SENIOR_EDITOR,
)
from researchhub_access_group.models import Permission
from user.constants.gatekeeper_constants import PERMISSIONS_DASH
from user.related_models.gatekeeper_model import Gatekeeper
from user.tests.helpers import create_hub_editor, create_random_default_user

CREATE_URL = "/api/hub/create_new_editor/"
DELETE_URL = "/api/hub/delete_editor/"


def create_editor_manager(unique_value):
    """A moderator who also holds PERMISSIONS_DASH."""
    user = create_random_default_user(unique_value, moderator=True)
    Gatekeeper.objects.create(email=user.email, type=PERMISSIONS_DASH)
    return user


def editor_permissions(user, hub):
    return Permission.objects.filter(
        user=user,
        content_type=ContentType.objects.get_for_model(Hub),
        object_id=hub.id,
    )


class EditorManagementAccessTests(APITestCase):
    def setUp(self):
        self.hub = create_hub("Target Hub")
        self.target = create_random_default_user("target")

    def _create(self, actor):
        if actor is not None:
            self.client.force_authenticate(actor)
        return self.client.post(
            CREATE_URL,
            {
                "editor_email": self.target.email,
                "editor_type": ASSISTANT_EDITOR,
                "selected_hub_id": self.hub.id,
            },
        )

    def _delete(self, actor):
        if actor is not None:
            self.client.force_authenticate(actor)
        return self.client.post(
            DELETE_URL,
            {"editor_email": self.target.email, "selected_hub_id": self.hub.id},
        )

    def _make_target_editor(self):
        Permission.objects.create(
            access_type=SENIOR_EDITOR,
            content_type=ContentType.objects.get_for_model(Hub),
            object_id=self.hub.id,
            user=self.target,
        )

    def test_anonymous_is_rejected(self):
        # Act
        create_response = self._create(None)
        delete_response = self._delete(None)

        # Assert
        self.assertIn(create_response.status_code, (401, 403))
        self.assertIn(delete_response.status_code, (401, 403))
        self.assertFalse(editor_permissions(self.target, self.hub).exists())

    def test_rejected_actors(self):
        # Arrange
        normal_user = create_random_default_user("normal")
        hub_editor, _ = create_hub_editor("editor", "Editor Hub")
        moderator = create_random_default_user("moderator", moderator=True)
        senior_editor_same_hub = create_random_default_user("senior")
        Permission.objects.create(
            access_type=SENIOR_EDITOR,
            content_type=ContentType.objects.get_for_model(Hub),
            object_id=self.hub.id,
            user=senior_editor_same_hub,
        )

        for actor in (normal_user, hub_editor, moderator, senior_editor_same_hub):
            with self.subTest(actor=actor.email):
                # Act
                response = self._create(actor)

                # Assert
                self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
                self.assertFalse(editor_permissions(self.target, self.hub).exists())

        self._make_target_editor()
        for actor in (normal_user, hub_editor, moderator):
            with self.subTest(actor=actor.email, action="delete"):
                # Act
                response = self._delete(actor)

                # Assert
                self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
                self.assertTrue(editor_permissions(self.target, self.hub).exists())

    def test_moderator_with_permissions_dash_can_create_and_delete(self):
        # Arrange
        manager = create_editor_manager("manager")

        # Act
        create_response = self._create(manager)

        # Assert
        self.assertEqual(create_response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            editor_permissions(self.target, self.hub).get().access_type,
            ASSISTANT_EDITOR,
        )

        # Act
        delete_response = self._delete(manager)

        # Assert
        self.assertEqual(delete_response.status_code, status.HTTP_200_OK)
        self.assertFalse(editor_permissions(self.target, self.hub).exists())

    def test_permissions_dash_without_moderator_is_rejected(self):
        # Arrange: a plain user and an editor of another hub, both on the list
        plain_holder = create_random_default_user("plain_holder")
        editor_holder, _ = create_hub_editor("editor_holder", "Other Hub")
        for holder in (plain_holder, editor_holder):
            Gatekeeper.objects.create(email=holder.email, type=PERMISSIONS_DASH)

        for actor in (plain_holder, editor_holder):
            with self.subTest(actor=actor.email):
                # Act
                response = self._create(actor)

                # Assert
                self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(editor_permissions(self.target, self.hub).exists())

    def test_staff_flag_alone_is_not_enough(self):
        # Arrange
        staff = create_random_default_user("staff")
        staff.is_staff = True
        staff.save()

        # Act
        response = self._create(staff)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_permissions_dash_matches_email_case_insensitively(self):
        # Arrange
        manager = create_random_default_user("upper", moderator=True)
        Gatekeeper.objects.create(email=manager.email.upper(), type=PERMISSIONS_DASH)

        # Act
        response = self._create(manager)

        # Assert: the right covers every hub, not one hub at a time
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(editor_permissions(self.target, self.hub).exists())

    def test_permissions_dash_linked_by_user_survives_email_change(self):
        # Arrange
        holder = create_random_default_user("holder", moderator=True)
        Gatekeeper.objects.create(user=holder, type=PERMISSIONS_DASH)
        holder.email = "changed@example.com"
        holder.save()

        # Act
        response = self._create(holder)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_other_gatekeeper_types_are_not_enough(self):
        # Arrange
        holder = create_random_default_user("eln", moderator=True)
        Gatekeeper.objects.create(email=holder.email, type="ELN")

        # Act
        response = self._create(holder)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class EditorManagementValidationTests(APITestCase):
    def setUp(self):
        self.hub = create_hub("Validation Hub")
        self.target = create_random_default_user("target")
        self.manager = create_editor_manager("manager")
        self.client.force_authenticate(self.manager)

    def _create(self, **overrides):
        data = {
            "editor_email": self.target.email,
            "editor_type": ASSOCIATE_EDITOR,
            "selected_hub_id": self.hub.id,
            **overrides,
        }
        return self.client.post(CREATE_URL, data)

    def test_rejects_unknown_editor_types(self):
        for editor_type in (ADMIN, "EDITOR", "x", ""):
            with self.subTest(editor_type=editor_type):
                # Act
                response = self._create(editor_type=editor_type)

                # Assert
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(
            Permission.objects.filter(
                user=self.target,
                content_type=ContentType.objects.get_for_model(Hub),
            ).exists()
        )

    def test_rejects_missing_or_removed_hub(self):
        # Arrange
        removed_hub = create_hub("Removed Hub")
        removed_hub.is_removed = True
        removed_hub.save()

        for hub_id in (removed_hub.id, 999999, "abc"):
            with self.subTest(hub_id=hub_id):
                # Act
                response = self._create(selected_hub_id=hub_id)

                # Assert
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(
            Permission.objects.filter(
                user=self.target,
                content_type=ContentType.objects.get_for_model(Hub),
            ).exists()
        )

    def test_unknown_email_returns_404_without_internals(self):
        # Act
        response = self._create(editor_email="nobody@example.com")

        # Assert
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertNotIn("DoesNotExist", str(response.data))

    def test_email_lookup_is_case_insensitive(self):
        # Act
        response = self._create(editor_email=self.target.email.upper())

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(editor_permissions(self.target, self.hub).exists())

    def test_rejects_suspended_user(self):
        # Arrange
        self.target.is_suspended = True
        self.target.save()

        # Act
        response = self._create()

        # Assert
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(editor_permissions(self.target, self.hub).exists())

    def test_repeat_grant_keeps_one_row_and_updates_type(self):
        # Act
        self._create(editor_type=ASSISTANT_EDITOR)
        self._create(editor_type=ASSISTANT_EDITOR)
        self._create(editor_type=SENIOR_EDITOR)

        # Assert
        permission = editor_permissions(self.target, self.hub).get()
        self.assertEqual(permission.access_type, SENIOR_EDITOR)
        # Grant, then one change; the repeated identical grant is not logged
        self.assertEqual(
            LogEntry.objects.filter(object_id=str(self.target.id)).count(), 2
        )

    def test_grant_and_revoke_are_logged(self):
        # Act
        self._create()
        self.client.post(
            DELETE_URL,
            {"editor_email": self.target.email, "selected_hub_id": self.hub.id},
        )

        # Assert
        entries = LogEntry.objects.filter(
            user=self.manager, object_id=str(self.target.id)
        ).order_by("id")
        self.assertEqual(entries.count(), 2)
        self.assertIn(ASSOCIATE_EDITOR, entries[0].change_message)
        self.assertIn(str(self.hub.id), entries[0].change_message)
        self.assertIn("Removed", entries[1].change_message)

    def test_delete_without_editor_role_is_a_noop(self):
        # Act
        response = self.client.post(
            DELETE_URL,
            {"editor_email": self.target.email, "selected_hub_id": self.hub.id},
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(
            LogEntry.objects.filter(object_id=str(self.target.id)).exists()
        )


class HubListEditorPrivacyTests(APITestCase):
    def setUp(self):
        cache.clear()

    def test_hub_endpoints_do_not_expose_editor_emails(self):
        # Arrange
        editor, hub = create_hub_editor("public", "Public Hub")

        for url in (
            "/api/hub/",
            f"/api/hub/{hub.id}/",
            "/api/hub/?ordering=-paper_count,-discussion_count,id",
        ):
            with self.subTest(url=url):
                # Act
                response = self.client.get(url)

                # Assert
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertNotIn(editor.email, str(response.data))
