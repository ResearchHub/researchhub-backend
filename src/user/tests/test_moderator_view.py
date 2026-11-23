from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from user.tests.helpers import (
    create_hub_editor,
    create_user,
)


class ModeratorTests(TestCase):
    def setUp(self):
        self.client = APIClient()

    def test_moderator_can_view_details(self):
        self.user = create_user(
            email="mod@example.com",
            first_name="Moderator",
            last_name="mod",
            moderator=True,
        )

        self.client.force_authenticate(user=self.user)

        url = f"/api/moderator/{self.user.id}/user_details/"
        response = self.client.get(url, {})
        self.assertIn("id", response.data)

    def test_moderator_details_include_risk_score(self):
        # Arrange
        moderator = create_user(email="mod@example.com", moderator=True)
        self.client.force_authenticate(user=moderator)

        # Act
        response = self.client.get(f"/api/moderator/{moderator.id}/user_details/")

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("risk_score", response.data)

    def test_hub_editor_can_view_details_without_risk_score(self):
        # Arrange
        editor, _ = create_hub_editor("modview_editor", "Editor Hub")
        target = create_user(email="target@example.com")
        self.client.force_authenticate(user=editor)

        # Act
        response = self.client.get(f"/api/moderator/{target.id}/user_details/")

        # Assert: editors keep access to basic moderator info, but not risk score
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("id", response.data)
        self.assertNotIn("risk_score", response.data)

    def test_hub_editor_cannot_view_risk_score_events(self):
        # Arrange
        editor, _ = create_hub_editor("modview_editor_events", "Editor Hub")
        target = create_user(email="target@example.com")
        self.client.force_authenticate(user=editor)

        # Act
        response = self.client.get(f"/api/moderator/{target.id}/risk_score_events/")

        # Assert
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_non_moderator_cannot_view_details(self):
        self.user = create_user(
            email="user@example.com",
            first_name="Moderator",
            last_name="user",
            moderator=False,
        )

        self.client.force_authenticate(user=self.user)

        url = f"/api/moderator/{self.user.id}/user_details/"
        response = self.client.get(url, {})
        self.assertNotIn("id", response.data)

    def test_moderator_can_view_risk_score_events(self):
        moderator = create_user(email="mod@example.com", moderator=True)
        self.client.force_authenticate(user=moderator)

        url = f"/api/moderator/{moderator.id}/risk_score_events/"
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_non_moderator_cannot_view_risk_score_events(self):
        non_moderator = create_user(email="user@example.com", moderator=False)
        self.client.force_authenticate(user=non_moderator)

        url = f"/api/moderator/{non_moderator.id}/risk_score_events/"
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_user_list_leaves_out_the_research_ai_tier(self):
        # Arrange
        moderator = create_user(email="mod@example.com", moderator=True)
        create_user(email="listed@example.com")
        self.client.force_authenticate(user=moderator)

        # Act
        response = self.client.get("/api/moderator/")

        # Assert: resolving each listed user's tier would cost queries per row.
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        rows = response.data.get("results", response.data)
        self.assertTrue(rows)
        self.assertNotIn("research_ai_tier", rows[0])


class ModeratorViewWriteLockTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.target = create_user(email="victim@example.com")

    def test_nobody_can_write_users_through_moderator_view(self):
        # Arrange
        editor, _ = create_hub_editor("modview_writer", "Editor Hub")
        moderator = create_user(email="mod_writer@example.com", moderator=True)
        url = f"/api/moderator/{self.target.id}/"

        for actor in (editor, moderator):
            with self.subTest(actor=actor.email):
                self.client.force_authenticate(user=actor)

                # Act
                responses = [
                    self.client.patch(url, {"email": "attacker@example.com"}),
                    self.client.put(url, {"email": "attacker@example.com"}),
                    self.client.delete(url),
                    self.client.post("/api/moderator/", {"email": "new@example.com"}),
                ]

                # Assert
                for response in responses:
                    self.assertEqual(
                        response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED
                    )

        self.target.refresh_from_db()
        self.assertEqual(self.target.email, "victim@example.com")
        self.assertFalse(self.target.is_removed)

    def test_only_moderators_can_list_users(self):
        # Arrange
        editor, _ = create_hub_editor("modview_lister", "Editor Hub")
        moderator = create_user(email="mod_lister@example.com", moderator=True)

        # Act
        self.client.force_authenticate(user=editor)
        editor_response = self.client.get("/api/moderator/")
        self.client.force_authenticate(user=moderator)
        moderator_response = self.client.get("/api/moderator/")

        # Assert
        self.assertEqual(editor_response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(moderator_response.status_code, status.HTTP_200_OK)
