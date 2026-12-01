from unittest.mock import patch

from rest_framework.test import APITestCase

from organizations.models import NonprofitFundraiseLink, NonprofitOrg
from purchase.models import (
    DafGrantPledge,
    Fundraise,
    RscExchangeRate,
    UsdFundraiseContribution,
)
from purchase.related_models.constants.currency import USD
from reputation.models import BountyFee
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import PREREGISTRATION
from user.related_models.follow_model import Follow
from user.tests.helpers import create_random_authenticated_user, create_user

BASE_URL = "/api/daf_grant_pledge/"


@patch("purchase.services.daf_grant_pledge_service.track_revenue_event")
class DafGrantPledgeViewTests(APITestCase):
    def setUp(self):
        self.moderator = create_random_authenticated_user("daf_mod", moderator=True)
        self.donor = create_random_authenticated_user("daf_donor")
        self.other = create_random_authenticated_user("daf_other")
        self.post = create_post(
            created_by=self.moderator, document_type=PREREGISTRATION
        )

        RscExchangeRate.objects.create(
            rate=0.5,
            real_rate=0.5,
            price_source="COIN_GECKO",
            target_currency="USD",
        )
        create_user(email="bank@researchhub.com")
        BountyFee.objects.create(rh_pct=0.07, dao_pct=0.02)

        self.client.force_authenticate(self.moderator)
        response = self.client.post(
            "/api/fundraise/",
            {
                "post_id": self.post.id,
                "recipient_user_id": self.moderator.id,
                "goal_amount": 10000,
                "goal_currency": "USD",
            },
        )
        self.fundraise = Fundraise.objects.get(id=response.data["id"])
        nonprofit = NonprofitOrg.objects.create(
            name="Test Nonprofit", endaoment_org_id="org_123"
        )
        NonprofitFundraiseLink.objects.create(
            nonprofit=nonprofit, fundraise=self.fundraise
        )

    # Helpers

    def _start(self, user=None, amount_cents=500000, provider="FIDELITY"):
        self.client.force_authenticate(user or self.donor)
        return self.client.post(
            BASE_URL,
            {
                "fundraise_id": self.fundraise.id,
                "amount_cents": amount_cents,
                "provider": provider,
            },
        )

    def _confirm(self, pledge_id, user=None):
        self.client.force_authenticate(user or self.donor)
        return self.client.post(f"{BASE_URL}{pledge_id}/confirm/")

    def _mark_received(self, pledge_id, user=None):
        self.client.force_authenticate(user or self.moderator)
        return self.client.post(f"{BASE_URL}{pledge_id}/mark_received/")

    # Start

    def test_start_issues_code_and_grant_fields(self, _track):
        response = self._start()

        self.assertEqual(response.status_code, 201)
        data = response.data
        self.assertEqual(data["status"], "STARTED")
        self.assertEqual(data["amount_cents"], 500000)
        self.assertEqual(data["fee_cents"], 45000)
        self.assertEqual(data["grant_amount_cents"], 545000)
        self.assertEqual(data["provider_label"], "Fidelity Charitable")
        self.assertEqual(data["recipient_name"], "Endaoment")
        self.assertEqual(data["recipient_ein"], "84-4661797")
        self.assertRegex(data["reference_code"], r"^RH-[2-9A-HJKMNP-Z]{5}$")
        self.assertIn(data["reference_code"], data["grant_purpose"])
        self.assertIn("ResearchHub Charitable Fund", data["grant_purpose"])

    def test_start_reuses_unconfirmed_pledge(self, _track):
        first = self._start()
        second = self._start()

        self.assertEqual(first.data["id"], second.data["id"])
        self.assertEqual(DafGrantPledge.objects.count(), 1)

    def test_start_new_code_for_different_amount(self, _track):
        first = self._start(amount_cents=500000)
        second = self._start(amount_cents=600000)

        self.assertNotEqual(first.data["reference_code"], second.data["reference_code"])

    def test_start_rejects_amount_below_minimum(self, _track):
        response = self._start(amount_cents=50)

        self.assertEqual(response.status_code, 400)

    def test_start_rejects_unknown_provider(self, _track):
        response = self._start(provider="NOPE")

        self.assertEqual(response.status_code, 400)

    def test_start_rejects_closed_fundraise(self, _track):
        self.fundraise.status = Fundraise.CLOSED
        self.fundraise.save()

        response = self._start()

        self.assertEqual(response.status_code, 400)

    def test_start_requires_nonprofit(self, _track):
        NonprofitFundraiseLink.objects.filter(fundraise=self.fundraise).delete()

        response = self._start()

        self.assertEqual(response.status_code, 400)

    def test_start_requires_auth(self, _track):
        self.client.force_authenticate(None)
        response = self.client.post(BASE_URL, {})

        self.assertEqual(response.status_code, 401)

    # Confirm, list and cancel

    def test_confirm_marks_pending_and_follows(self, _track):
        pledge_id = self._start().data["id"]

        response = self._confirm(pledge_id)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "PENDING")
        self.assertIsNotNone(response.data["confirmed_date"])
        self.assertTrue(
            Follow.objects.filter(user=self.donor, object_id=self.post.id).exists()
        )

    def test_confirmed_pledge_gets_a_new_code_next_time(self, _track):
        first = self._start().data
        self._confirm(first["id"])

        second = self._start().data

        self.assertNotEqual(first["id"], second["id"])

    def test_cannot_confirm_someone_elses_pledge(self, _track):
        pledge_id = self._start().data["id"]

        response = self._confirm(pledge_id, user=self.other)

        self.assertEqual(response.status_code, 404)

    def test_list_shows_own_confirmed_pledges_only(self, _track):
        started = self._start(amount_cents=600000).data
        confirmed = self._start().data
        self._confirm(confirmed["id"])
        other = self._start(user=self.other).data
        self._confirm(other["id"], user=self.other)

        self.client.force_authenticate(self.donor)
        response = self.client.get(BASE_URL, {"fundraise_id": self.fundraise.id})

        ids = [p["id"] for p in response.data]
        self.assertEqual(ids, [confirmed["id"]])
        self.assertNotIn(started["id"], ids)

    def test_cancel(self, _track):
        pledge_id = self._start().data["id"]
        self._confirm(pledge_id)

        self.client.force_authenticate(self.donor)
        response = self.client.post(f"{BASE_URL}{pledge_id}/cancel/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "CANCELLED")

    # Privacy: a pending pledge never reaches public fundraise data

    def test_pending_pledge_does_not_count(self, _track):
        pledge_id = self._start().data["id"]
        self._confirm(pledge_id)

        self.fundraise.refresh_from_db()
        self.assertEqual(self.fundraise.get_amount_raised(USD), 0)
        self.assertFalse(UsdFundraiseContribution.objects.exists())

        self.client.force_authenticate(self.other)
        response = self.client.get(f"/api/fundraise/{self.fundraise.id}/")
        self.assertEqual(response.data["amount_raised"]["usd"], 0)

    # Moderation

    def test_moderation_requires_moderator(self, _track):
        self.client.force_authenticate(self.donor)
        response = self.client.get(f"{BASE_URL}moderation/")

        self.assertEqual(response.status_code, 403)

    def test_moderation_lists_pending_and_finds_by_code(self, _track):
        pledge = self._start().data
        self._confirm(pledge["id"])
        self._start(amount_cents=700000)  # started, not listed by default

        self.client.force_authenticate(self.moderator)
        pending = self.client.get(f"{BASE_URL}moderation/")
        by_code = self.client.get(
            f"{BASE_URL}moderation/",
            {"reference_code": pledge["reference_code"].lower()},
        )

        self.assertEqual([p["id"] for p in pending.data["results"]], [pledge["id"]])
        self.assertEqual(pending.data["results"][0]["user"]["id"], self.donor.id)
        self.assertEqual([p["id"] for p in by_code.data["results"]], [pledge["id"]])

    def test_mark_received_requires_moderator(self, _track):
        pledge_id = self._start().data["id"]

        response = self._mark_received(pledge_id, user=self.donor)

        self.assertEqual(response.status_code, 403)

    @patch(
        "purchase.services.fundraise_notification_service."
        "FundraiseNotificationService.notify_contribution_authors"
    )
    def test_mark_received_creates_contribution(self, mock_notify, mock_track):
        pledge_id = self._start().data["id"]
        self._confirm(pledge_id)

        with self.captureOnCommitCallbacks(execute=True):
            response = self._mark_received(pledge_id)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "RECEIVED")
        contribution = UsdFundraiseContribution.objects.get()
        self.assertEqual(contribution.user, self.donor)
        self.assertEqual(contribution.amount_cents, 500000)
        self.assertEqual(contribution.fee_cents, 45000)
        self.assertEqual(contribution.destination_org_id, "org_123")
        self.assertEqual(response.data["contribution"], contribution.id)
        self.assertEqual(self.fundraise.get_amount_raised(USD), 5000)
        mock_notify.assert_called_once_with(contribution.id, USD)
        mock_track.apply_async.assert_called_once()

    def test_mark_received_twice_fails(self, _track):
        pledge_id = self._start().data["id"]
        self._confirm(pledge_id)
        self._mark_received(pledge_id)

        response = self._mark_received(pledge_id)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(UsdFundraiseContribution.objects.count(), 1)

    def test_cannot_cancel_received_pledge(self, _track):
        pledge_id = self._start().data["id"]
        self._confirm(pledge_id)
        self._mark_received(pledge_id)

        self.client.force_authenticate(self.donor)
        response = self.client.post(f"{BASE_URL}{pledge_id}/cancel/")

        self.assertEqual(response.status_code, 400)
