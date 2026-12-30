from types import SimpleNamespace
from unittest import TestCase

from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from research_ai.services.recruiting_chat.gate_service import (
    READY,
    UNAVAILABLE,
    RecruitingGateService,
)

ACCESS_URL = "/api/research_ai/recruiting/access/"
ONBOARDING_URL = "/api/research_ai/recruiting/onboarding/"


def _create_users():
    user_model = get_user_model()
    return {
        "privileged": user_model.objects.create_user(
            username="staff@researchhub_test.com",
            password="password",
            email="staff@researchhub_test.com",
            is_staff=True,
        ),
        "ordinary": user_model.objects.create_user(
            username="ordinary@researchhub_test.com",
            password="password",
            email="ordinary@researchhub_test.com",
        ),
        "blocked": user_model.objects.create_user(
            username="blocked@researchhub_test.com",
            password="password",
            email="blocked@researchhub_test.com",
            probable_spammer=True,
        ),
    }


class RecruitingAccessViewTests(APITestCase):
    def setUp(self):
        self.users = _create_users()

    def test_requires_authentication(self):
        # Act
        response = self.client.get(ACCESS_URL)

        # Assert
        self.assertEqual(response.status_code, 401)

    def test_status_for_each_tier_with_no_setup(self):
        cases = [
            ("privileged", READY),
            ("ordinary", READY),
            ("blocked", UNAVAILABLE),
        ]
        for kind, expected in cases:
            with self.subTest(user=kind):
                # Arrange
                self.client.force_authenticate(self.users[kind])

                # Act
                response = self.client.get(ACCESS_URL)

                # Assert
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["status"], expected)

    def test_ready_body_shape(self):
        # Arrange
        self.client.force_authenticate(self.users["privileged"])

        # Act
        response = self.client.get(ACCESS_URL)

        # Assert
        self.assertEqual(
            response.json(),
            {
                "status": "ready",
                "plan": {
                    "extended": True,
                    "pass_expires_at": None,
                    "pass_price_usd": 50,
                    "pass_interval": "month",
                    "subscription": None,
                    "free_searches": 2,
                    "free_searches_left": None,
                    "can_start_search": True,
                    "free_visible_people": 5,
                    "free_followups": 3,
                },
            },
        )

    def test_the_onboarding_endpoint_is_gone(self):
        # Arrange
        self.client.force_authenticate(self.users["ordinary"])

        # Act
        response = self.client.post(ONBOARDING_URL, {}, format="json")

        # Assert
        self.assertEqual(response.status_code, 404)


class RecruitingGateServiceTests(TestCase):
    def _service(self, tier):
        return RecruitingGateService(
            tier_resolver=lambda _user: SimpleNamespace(name=tier)
        )

    def test_access_by_tier(self):
        cases = [
            ("privileged", READY),
            ("invited", READY),
            ("default", READY),
            ("blocked", UNAVAILABLE),
        ]
        for tier, expected in cases:
            with self.subTest(tier=tier):
                # Act
                access = self._service(tier).access(object())

                # Assert
                self.assertEqual(access.status, expected)
                self.assertEqual(access.allowed, expected == READY)

    def test_refusal(self):
        # Act
        ready = self._service("default").access(object())
        unavailable = self._service("blocked").access(object())

        # Assert
        self.assertIsNone(ready.refusal())
        self.assertEqual(
            unavailable.refusal(),
            {
                "detail": "Scientist Finder is not available for this account.",
                "code": "recruiting_unavailable",
            },
        )
