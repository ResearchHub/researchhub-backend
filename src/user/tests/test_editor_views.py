from rest_framework import status
from rest_framework.test import APITestCase

from user.constants.gatekeeper_constants import PERMISSIONS_DASH
from user.related_models.gatekeeper_model import Gatekeeper
from user.tests.helpers import create_hub_editor, create_random_default_user

EDITORS_URL = "/api/moderators/get_editors_by_contributions/"
CONTRIBUTORS_URL = "/api/get_hub_active_contributors/"
DATES = {
    "startDate": "2026-01-01T00:00:00.000Z",
    "endDate": "2026-02-01T00:00:00.000Z",
}


class EditorDashboardAccessTests(APITestCase):
    def setUp(self):
        self.editor, _ = create_hub_editor("dash_editor", "Dash Hub")

    def _get_both(self):
        return (
            self.client.get(EDITORS_URL),
            self.client.get(
                CONTRIBUTORS_URL, {"userIds": str(self.editor.id), **DATES}
            ),
        )

    def test_non_moderators_are_rejected(self):
        normal_user = create_random_default_user("dash_normal")
        staff = create_random_default_user("dash_staff")
        staff.is_staff = True
        staff.save()
        dash_holder = create_random_default_user("dash_holder")
        Gatekeeper.objects.create(email=dash_holder.email, type=PERMISSIONS_DASH)

        for actor in (None, normal_user, self.editor, staff, dash_holder):
            with self.subTest(actor=getattr(actor, "email", "anonymous")):
                # Arrange
                self.client.force_authenticate(actor)

                # Act
                responses = self._get_both()

                # Assert
                for response in responses:
                    self.assertIn(response.status_code, (401, 403))

    def test_moderator_is_allowed(self):
        # Arrange
        moderator = create_random_default_user("dash_mod", moderator=True)
        self.client.force_authenticate(moderator)

        # Act
        responses = self._get_both()

        # Assert
        for response in responses:
            self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_active_contributors_validates_user_ids(self):
        # Arrange
        moderator = create_random_default_user("dash_mod2", moderator=True)
        self.client.force_authenticate(moderator)

        # Act
        bad_ids = self.client.get(CONTRIBUTORS_URL, {"userIds": "1,abc", **DATES})
        too_many = self.client.get(
            CONTRIBUTORS_URL,
            {"userIds": ",".join(str(i) for i in range(1, 52)), **DATES},
        )
        missing_user = self.client.get(
            CONTRIBUTORS_URL, {"userIds": "99999999", **DATES}
        )

        # Assert
        self.assertEqual(bad_ids.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(too_many.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(missing_user.status_code, status.HTTP_200_OK)

    def test_editors_list_invalid_page_is_404(self):
        # Arrange
        moderator = create_random_default_user("dash_mod3", moderator=True)
        self.client.force_authenticate(moderator)

        # Act
        response = self.client.get(EDITORS_URL, {"page": "abc"})

        # Assert
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
