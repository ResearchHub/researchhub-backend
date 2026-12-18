from rest_framework.test import APITestCase

from feed.serializers import SimpleAuthorSerializer
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from user.models import User
from user.serializers import DynamicUserSerializer, MinimalUserSerializer
from user.tests.helpers import create_random_authenticated_user, create_user


def create_pseudonymous_user(email="anon@example.com"):
    """A user whose public author name differs from their signup name."""
    user = create_user(first_name="Signup", last_name="Name", email=email)
    author = user.author_profile
    author.first_name = "Public"
    author.last_name = "Alias"
    author.save(update_fields=["first_name", "last_name"])
    return User.objects.get(id=user.id)


class PublicNameTests(APITestCase):
    def test_public_name_comes_from_author_profile(self):
        # Arrange
        user = create_pseudonymous_user()

        # Act
        names = (user.public_first_name, user.public_last_name, user.public_full_name)

        # Assert
        self.assertEqual(names, ("Public", "Alias", "Public Alias"))

    def test_public_name_falls_back_to_signup_name_without_author_profile(self):
        # Arrange
        user = User(first_name="Signup", last_name="Name")

        # Act
        full_name = user.public_full_name

        # Assert
        self.assertEqual(full_name, "Signup Name")

    def test_serializers_show_public_name_not_signup_name(self):
        # Arrange
        user = create_pseudonymous_user()
        payloads = {
            "feed author": SimpleAuthorSerializer(user.author_profile).data["user"],
            "dynamic user": DynamicUserSerializer(
                user, _include_fields=["id", "first_name", "last_name"]
            ).data,
            "minimal user": MinimalUserSerializer(user).data,
        }

        for label, payload in payloads.items():
            with self.subTest(label):
                # Act
                names = (payload["first_name"], payload["last_name"])

                # Assert
                self.assertEqual(names, ("Public", "Alias"))


class UserListByAuthorProfileTests(APITestCase):
    def setUp(self):
        # The full user record includes balances, which need an exchange rate.
        RscExchangeRate.objects.create(rate=0.5, real_rate=0.5, target_currency="USD")
        self.target = create_pseudonymous_user()
        self.url = f"/api/user/?author_profile={self.target.author_profile.id}"

    def test_anonymous_request_returns_nothing(self):
        # Act
        response = self.client.get(self.url)

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["results"], [])

    def test_other_user_cannot_read_someone_elses_record(self):
        # Arrange
        other = create_random_authenticated_user("other_user")
        self.client.force_authenticate(other)

        # Act
        response = self.client.get(self.url)

        # Assert
        self.assertEqual(response.data["results"], [])

    def test_owner_can_read_own_record(self):
        # Arrange
        self.client.force_authenticate(self.target)

        # Act
        response = self.client.get(self.url)

        # Assert
        self.assertEqual([r["id"] for r in response.data["results"]], [self.target.id])

    def test_staff_can_read_any_record(self):
        # Arrange
        staff = create_random_authenticated_user("staff_user")
        staff.is_staff = True
        staff.save(update_fields=["is_staff"])
        self.client.force_authenticate(staff)

        # Act
        response = self.client.get(self.url)

        # Assert
        self.assertEqual([r["id"] for r in response.data["results"]], [self.target.id])
