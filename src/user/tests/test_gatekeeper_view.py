from rest_framework import status
from rest_framework.test import APITestCase

from user.constants.gatekeeper_constants import PERMISSIONS_DASH
from user.related_models.gatekeeper_model import Gatekeeper
from user.tests.helpers import create_hub_editor, create_random_default_user

URL = "/api/gatekeeper/"


class GatekeeperAccessTests(APITestCase):
    def _payload(self, user):
        return {"email": user.email, "type": PERMISSIONS_DASH}

    def test_non_staff_cannot_manage_gatekeeper(self):
        # Arrange
        moderator = create_random_default_user("gk_mod", moderator=True)
        editor, _ = create_hub_editor("gk_editor", "GK Hub")
        normal_user = create_random_default_user("gk_normal")
        existing = Gatekeeper.objects.create(email="x@example.com", type="ELN")

        for actor in (moderator, editor, normal_user):
            with self.subTest(actor=actor.email):
                self.client.force_authenticate(actor)

                # Act
                list_response = self.client.get(URL)
                create_response = self.client.post(URL, self._payload(actor))
                delete_response = self.client.delete(f"{URL}{existing.id}/")

                # Assert
                self.assertEqual(list_response.status_code, 403)
                self.assertEqual(create_response.status_code, 403)
                self.assertEqual(delete_response.status_code, 403)
        self.assertFalse(Gatekeeper.objects.filter(type=PERMISSIONS_DASH).exists())
        self.assertTrue(Gatekeeper.objects.filter(id=existing.id).exists())

    def test_staff_can_manage_gatekeeper(self):
        # Arrange
        staff = create_random_default_user("gk_staff")
        staff.is_staff = True
        staff.save()
        self.client.force_authenticate(staff)

        # Act
        response = self.client.post(URL, self._payload(staff))

        # Assert
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_check_current_user_still_works_for_holders(self):
        # Arrange
        holder = create_random_default_user("gk_holder")
        Gatekeeper.objects.create(email=holder.email, type=PERMISSIONS_DASH)
        self.client.force_authenticate(holder)

        # Act
        response = self.client.get(
            f"{URL}check_current_user/", {"type": PERMISSIONS_DASH}
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
