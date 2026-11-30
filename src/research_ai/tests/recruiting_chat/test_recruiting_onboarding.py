from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APITestCase

from research_ai.models import RecruiterProfile
from research_ai.services.recruiting_chat.onboarding_service import (
    NEEDS_ONBOARDING,
    READY,
    TERMS_VERSION,
    UNAVAILABLE,
    RecruiterOnboardingService,
    RecruitingUnavailableError,
)
from research_ai.tests.recruiting_chat.helpers import onboard_recruiter

ACCESS_URL = "/api/research_ai/recruiting/access/"
ONBOARDING_URL = "/api/research_ai/recruiting/onboarding/"

VALID_BODY = {
    "company": "Company Placeholder",
    "hiring_focus": "Protein chemists",
    "accept_terms": True,
}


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

    # (open, user, onboarded) -> expected status
    MATRIX = [
        (False, "privileged", False, NEEDS_ONBOARDING),
        (False, "privileged", True, READY),
        (False, "ordinary", False, UNAVAILABLE),
        (False, "ordinary", True, UNAVAILABLE),
        (False, "blocked", False, UNAVAILABLE),
        (False, "blocked", True, UNAVAILABLE),
        (True, "privileged", False, NEEDS_ONBOARDING),
        (True, "privileged", True, READY),
        (True, "ordinary", False, NEEDS_ONBOARDING),
        (True, "ordinary", True, READY),
        (True, "blocked", False, UNAVAILABLE),
        (True, "blocked", True, UNAVAILABLE),
    ]

    def test_requires_authentication(self):
        # Act
        response = self.client.get(ACCESS_URL)

        # Assert
        self.assertEqual(response.status_code, 401)

    def test_status_for_each_tier_with_recruiting_closed_and_open(self):
        for is_open, kind, onboarded, expected in self.MATRIX:
            with self.subTest(open=is_open, user=kind, onboarded=onboarded):
                # Arrange
                user = self.users[kind]
                RecruiterProfile.objects.filter(user=user).delete()
                if onboarded:
                    onboard_recruiter(user)
                self.client.force_authenticate(user)

                # Act
                with override_settings(RESEARCH_AI_RECRUITING_OPEN=is_open):
                    response = self.client.get(ACCESS_URL)

                # Assert
                self.assertEqual(response.status_code, 200)
                body = response.json()
                self.assertEqual(body["status"], expected)
                if expected == READY:
                    self.assertEqual(body["profile"]["company"], "Company Placeholder")
                    self.assertEqual(
                        body["profile"]["hiring_focus"], "Protein chemists"
                    )
                    self.assertTrue(body["profile"]["onboarded_date"])
                else:
                    self.assertIsNone(body["profile"])

    def test_ready_body_shape(self):
        # Arrange
        profile = onboard_recruiter(self.users["privileged"])
        self.client.force_authenticate(self.users["privileged"])

        # Act
        response = self.client.get(ACCESS_URL)

        # Assert
        self.assertEqual(
            response.json(),
            {
                "status": "ready",
                "profile": {
                    "company": "Company Placeholder",
                    "hiring_focus": "Protein chemists",
                    "onboarded_date": profile.created_date.isoformat().replace(
                        "+00:00", "Z"
                    ),
                },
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


class RecruitingOnboardingViewTests(APITestCase):
    def setUp(self):
        self.users = _create_users()
        self.staff = self.users["privileged"]

    def test_requires_authentication(self):
        # Act
        response = self.client.post(ONBOARDING_URL, VALID_BODY, format="json")

        # Assert
        self.assertEqual(response.status_code, 401)

    def test_creates_the_profile_and_records_the_terms(self):
        # Arrange
        self.client.force_authenticate(self.staff)

        # Act
        response = self.client.post(
            ONBOARDING_URL,
            {**VALID_BODY, "company": "  Company Placeholder  "},
            format="json",
        )

        # Assert
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual(body["status"], "ready")
        self.assertEqual(body["profile"]["company"], "Company Placeholder")
        self.assertEqual(body["profile"]["hiring_focus"], "Protein chemists")
        profile = RecruiterProfile.objects.get(user=self.staff)
        self.assertEqual(profile.terms_version, TERMS_VERSION)
        self.assertIsNotNone(profile.terms_accepted_at)
        self.assertEqual(self.client.get(ACCESS_URL).json(), body)

    def test_onboarding_again_updates_the_fields_but_not_the_acceptance(self):
        # Arrange
        self.client.force_authenticate(self.staff)
        self.client.post(ONBOARDING_URL, VALID_BODY, format="json")
        original = RecruiterProfile.objects.get(user=self.staff)
        RecruiterProfile.objects.filter(pk=original.pk).update(
            terms_version="tos-older",
            terms_accepted_at=original.terms_accepted_at - timedelta(days=30),
        )

        # Act
        response = self.client.post(
            ONBOARDING_URL,
            {**VALID_BODY, "company": "Other Placeholder", "hiring_focus": "Chemists"},
            format="json",
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["profile"]["company"], "Other Placeholder")
        self.assertEqual(response.json()["profile"]["hiring_focus"], "Chemists")
        profile = RecruiterProfile.objects.get(user=self.staff)
        self.assertEqual(profile.pk, original.pk)
        self.assertEqual(profile.terms_version, "tos-older")
        self.assertEqual(
            profile.terms_accepted_at,
            original.terms_accepted_at - timedelta(days=30),
        )
        self.assertEqual(profile.created_date, original.created_date)

    def test_validation_failures(self):
        # Arrange
        self.client.force_authenticate(self.staff)
        cases = {
            "blank company": ({"company": ""}, "company"),
            "whitespace company": ({"company": "   "}, "company"),
            "long company": ({"company": "x" * 201}, "company"),
            "missing company": ({"company": None}, "company"),
            "blank hiring focus": ({"hiring_focus": ""}, "hiring_focus"),
            "long hiring focus": ({"hiring_focus": "x" * 501}, "hiring_focus"),
            "terms not accepted": ({"accept_terms": False}, "accept_terms"),
            "terms missing": ({"accept_terms": None}, "accept_terms"),
        }

        for name, (change, field) in cases.items():
            with self.subTest(name):
                body = {
                    key: value
                    for key, value in {**VALID_BODY, **change}.items()
                    if value is not None
                }

                # Act
                response = self.client.post(ONBOARDING_URL, body, format="json")

                # Assert
                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.json())
        self.assertFalse(RecruiterProfile.objects.exists())

    def test_text_at_the_length_limits_is_accepted(self):
        # Arrange
        self.client.force_authenticate(self.staff)

        # Act: the padding is trimmed before the limit applies.
        response = self.client.post(
            ONBOARDING_URL,
            {**VALID_BODY, "company": " " + "x" * 200, "hiring_focus": "y" * 500},
            format="json",
        )

        # Assert
        self.assertEqual(response.status_code, 201)

    def test_users_who_may_not_onboard_are_refused(self):
        refused = ((False, "ordinary"), (False, "blocked"), (True, "blocked"))
        for is_open, kind in refused:
            with self.subTest(open=is_open, user=kind):
                # Arrange
                self.client.force_authenticate(self.users[kind])

                # Act
                with override_settings(RESEARCH_AI_RECRUITING_OPEN=is_open):
                    response = self.client.post(
                        ONBOARDING_URL, VALID_BODY, format="json"
                    )

                # Assert
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json()["code"], "recruiting_unavailable")
                self.assertTrue(response.json()["detail"])
        self.assertFalse(RecruiterProfile.objects.exists())

    def test_refusal_comes_before_validation(self):
        # Arrange
        self.client.force_authenticate(self.users["ordinary"])

        # Act
        response = self.client.post(ONBOARDING_URL, {}, format="json")

        # Assert
        self.assertEqual(response.status_code, 403)

    @override_settings(RESEARCH_AI_RECRUITING_OPEN=True)
    def test_with_recruiting_open_an_ordinary_user_may_onboard(self):
        # Arrange
        self.client.force_authenticate(self.users["ordinary"])

        # Act
        response = self.client.post(ONBOARDING_URL, VALID_BODY, format="json")

        # Assert
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["status"], "ready")


class RecruiterOnboardingServiceTests(TestCase):
    NOW = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="user@researchhub_test.com",
            password="password",
            email="user@researchhub_test.com",
        )

    def _service(self, tier="default", *, recruiting_open=False):
        return RecruiterOnboardingService(
            tier_resolver=lambda _user: SimpleNamespace(name=tier),
            recruiting_open=recruiting_open,
            clock=lambda: self.NOW,
        )

    def test_may_onboard_by_tier_and_setting(self):
        cases = [
            ("privileged", False, True),
            ("invited", False, False),
            ("default", False, False),
            ("blocked", False, False),
            ("privileged", True, True),
            ("invited", True, True),
            ("default", True, True),
            ("blocked", True, False),
        ]
        for tier, is_open, expected in cases:
            with self.subTest(tier=tier, open=is_open):
                # Act
                allowed = self._service(tier, recruiting_open=is_open).may_onboard(
                    self.user
                )

                # Assert
                self.assertEqual(allowed, expected)

    def test_reads_the_setting_when_not_injected(self):
        # Arrange
        service = RecruiterOnboardingService(
            tier_resolver=lambda _user: SimpleNamespace(name="default")
        )

        # Act / Assert
        with override_settings(RESEARCH_AI_RECRUITING_OPEN=False):
            self.assertFalse(service.may_onboard(self.user))
        with override_settings(RESEARCH_AI_RECRUITING_OPEN=True):
            self.assertTrue(service.may_onboard(self.user))

    def test_onboard_trims_and_stamps_the_terms(self):
        # Act
        access, created = self._service("privileged").onboard(
            self.user, company="  Company Placeholder ", hiring_focus="\tChemists\n"
        )

        # Assert
        self.assertTrue(created)
        self.assertEqual(access.status, READY)
        profile = RecruiterProfile.objects.get(user=self.user)
        self.assertEqual(profile.company, "Company Placeholder")
        self.assertEqual(profile.hiring_focus, "Chemists")
        self.assertEqual(profile.terms_version, TERMS_VERSION)
        self.assertEqual(profile.terms_accepted_at, self.NOW)

    def test_onboard_refuses_users_who_may_not(self):
        # Act / Assert
        with self.assertRaises(RecruitingUnavailableError):
            self._service("default").onboard(
                self.user, company="Company Placeholder", hiring_focus="Chemists"
            )
        self.assertFalse(RecruiterProfile.objects.exists())

    def test_access_withholds_the_profile_when_unavailable(self):
        # Arrange
        onboard_recruiter(self.user)

        # Act
        access = self._service("blocked").access(self.user)

        # Assert
        self.assertEqual(access.status, UNAVAILABLE)
        self.assertIsNone(access.profile)
        self.assertEqual(access.refusal()["code"], "recruiting_unavailable")

    def test_refusal_codes(self):
        # Act
        needs = self._service("privileged").access(self.user)
        onboard_recruiter(self.user)
        ready = self._service("privileged").access(self.user)

        # Assert
        self.assertEqual(needs.status, NEEDS_ONBOARDING)
        self.assertEqual(needs.refusal()["code"], "recruiting_onboarding_required")
        self.assertFalse(needs.allowed)
        self.assertTrue(ready.allowed)
        self.assertIsNone(ready.refusal())
