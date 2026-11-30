from decimal import Decimal
from unittest.mock import patch

from rest_framework.response import Response
from rest_framework.test import APITestCase

from organizations.models import NonprofitFundraiseLink, NonprofitOrg
from purchase.endaoment import EndaomentClient
from purchase.endaoment.service import EndaomentService
from purchase.models import DafGrant, FundingPool, Fundraise, Grant
from purchase.services.fundraise_notification_service import (
    FundraiseNotificationService,
)
from purchase.services.fundraise_service import FundraiseService
from purchase.tasks import receive_completed_daf_grants
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
)
from user.related_models.follow_model import Follow
from user.tests.helpers import create_random_authenticated_user


class DafGrantTests(APITestCase):
    def setUp(self) -> None:
        applicant = create_random_authenticated_user("daf_grant_applicant")
        proposal = create_post(created_by=applicant, document_type=PREREGISTRATION)
        self.fundraise = FundraiseService().create_fundraise_with_escrow(
            user=applicant,
            unified_document=proposal.unified_document,
            goal_amount=Decimal("20000.00"),
            goal_currency="USD",
        )
        nonprofit = NonprofitOrg.objects.create(
            name="Nonprofit", endaoment_org_id="org-1"
        )
        self.nonprofit_link = NonprofitFundraiseLink.objects.create(
            fundraise=self.fundraise, nonprofit=nonprofit
        )
        self.donor = create_random_authenticated_user("daf_grant_donor")
        self.moderator = create_random_authenticated_user(
            "daf_grant_moderator", moderator=True
        )
        self.endaoment_request = self._patch(
            EndaomentClient, "_do_request", return_value={"id": "pledge-1"}
        )
        self._patch(EndaomentService, "get_valid_access_token", return_value="token")

    def _patch(self, target: type, attribute: str, **kwargs):
        """Patch ``target.attribute`` for the rest of the test."""
        patcher = patch.object(target, attribute, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _post_grant(self, **target: int) -> Response:
        """Post a $500 Fidelity grant from the donor, to the proposal by default."""
        self.client.force_authenticate(self.donor)
        return self.client.post(
            "/api/daf_grant/",
            {
                **(target or {"fundraise": self.fundraise.id}),
                "amount_cents": 50000,
                "sponsor": DafGrant.Sponsor.FIDELITY_CHARITABLE,
            },
        )

    def _post_action(self, user, grant_id: int, action: str) -> Response:
        """Post a grant action (``cancel``, ``receive``) as ``user``."""
        self.client.force_authenticate(user)
        return self.client.post(f"/api/daf_grant/{grant_id}/{action}/")

    def _confirm_grant(self, grant_id: int) -> Response:
        """Confirm the grant with the donor's name and address."""
        self.client.force_authenticate(self.donor)
        return self.client.post(
            f"/api/daf_grant/{grant_id}/confirm/",
            {
                "first_name": "Ada",
                "last_name": "Lovelace",
                "address_line1": "1 Main St",
                "city": "Boston",
            },
        )

    def test_create_opens_grant_with_reference_code(self):
        """Posting a gift opens a started grant with its fee and purpose line."""
        # Arrange / Act
        response = self._post_grant()

        # Assert
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["status"], DafGrant.Status.STARTED)
        self.assertEqual(response.data["fee_cents"], 4500)
        self.assertRegex(response.data["reference_code"], r"^RH-[A-Z2-9]{6}$")
        self.assertTrue(
            response.data["grant_purpose"].endswith(response.data["reference_code"])
        )

    def test_create_reuses_unsent_grant(self):
        """Posting the same gift again returns the donor's unsent grant."""
        # Arrange
        first_grant_id = self._post_grant().data["id"]

        # Act
        response = self._post_grant()

        # Assert
        self.assertEqual(response.data["id"], first_grant_id)

    def test_confirm_pledges_grant_and_follows_proposal(self):
        """Confirming pledges the grant total at Endaoment and follows the proposal."""
        # Arrange
        grant_id = self._post_grant().data["id"]

        # Act
        response = self._confirm_grant(grant_id)

        # Assert
        self.assertEqual(response.data["status"], DafGrant.Status.RECOMMENDED)
        self.assertEqual(DafGrant.objects.get(id=grant_id).pledge_id, "pledge-1")
        pledge = self.endaoment_request.call_args.kwargs["json"]
        self.assertEqual(pledge["pledgedAmountMicroDollars"], "545000000")
        self.assertEqual(pledge["donorIdentity"]["address"]["city"], "Boston")
        self.assertTrue(Follow.objects.filter(user=self.donor).exists())

    def test_create_rejects_closed_fundraise(self):
        """A fundraise that is not open cannot take a grant."""
        # Arrange
        Fundraise.objects.filter(id=self.fundraise.id).update(status=Fundraise.CLOSED)

        # Act
        response = self._post_grant()

        # Assert
        self.assertEqual(response.status_code, 400)

    def test_create_rejects_fundraise_without_nonprofit(self):
        """A fundraise with no nonprofit cannot take a grant."""
        # Arrange
        self.nonprofit_link.delete()

        # Act
        response = self._post_grant()

        # Assert
        self.assertEqual(response.status_code, 400)

    def test_pending_lists_grants_moderators_cannot_see_in_their_own_list(self):
        """Moderators find grants in the pending list, not their own list."""
        # Arrange
        grant_id = self._post_grant().data["id"]
        self.client.force_authenticate(self.moderator)

        # Act
        own_list = self.client.get(f"/api/daf_grant/?fundraise={self.fundraise.id}")
        pending_list = self.client.get("/api/daf_grant/pending/")

        # Assert
        self.assertEqual(own_list.data["results"], [])
        [pending_grant] = pending_list.data["results"]
        self.assertEqual(pending_grant["id"], grant_id)
        self.assertEqual(pending_grant["donor_email"], self.donor.email)

    @patch.object(FundraiseNotificationService, "notify_contribution_authors")
    def test_receive_records_contribution(self, notify_contribution_authors):
        """Receiving a confirmed grant records its contribution and notifies."""
        # Arrange
        grant_id = self._post_grant().data["id"]
        self._confirm_grant(grant_id)

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            response = self._post_action(self.moderator, grant_id, "receive")

        # Assert
        grant = DafGrant.objects.get(id=grant_id)
        self.assertEqual(response.data["status"], DafGrant.Status.RECEIVED)
        self.assertEqual(grant.contribution.amount_cents, 50000)
        self.assertEqual(grant.contribution.destination_org_id, "org-1")
        self.assertEqual(
            grant.contribution.origin_fund_id,
            f"daf:FIDELITY_CHARITABLE:{grant.reference_code}",
        )
        notify_contribution_authors.assert_called_once()

    @patch.object(FundraiseNotificationService, "notify_grant_authors_usd")
    def test_receive_records_pool_grant_on_funding_pool(self, notify_grant_authors):
        """Receiving a grant to an RFP records the gift on its funding pool."""
        # Arrange
        rfp = create_post(created_by=self.moderator, document_type=GRANT)
        pool = FundingPool.objects.create(
            grant=Grant.objects.create(
                created_by=self.moderator,
                unified_document=rfp.unified_document,
                amount=1000,
                currency="USD",
                organization="Org",
                description="RFP",
                status=Grant.OPEN,
                accepts_daf=True,
            ),
            created_by=self.moderator,
        )
        grant_id = self._post_grant(funding_pool=pool.id).data["id"]
        self._confirm_grant(grant_id)

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            self._post_action(self.moderator, grant_id, "receive")

        # Assert
        contribution = DafGrant.objects.get(id=grant_id).contribution
        self.assertEqual(contribution.funding_pool, pool)
        self.assertEqual(pool.daf_holding_cents(), 50000)
        notify_grant_authors.assert_called_once()

    @patch.object(FundraiseNotificationService, "notify_contribution_authors")
    def test_receive_completed_grants_receives_pledged_grant(self, _):
        """A grant whose pledge Endaoment completed is received on the next poll."""
        # Arrange
        grant_id = self._post_grant().data["id"]
        self._confirm_grant(grant_id)
        self.endaoment_request.return_value = {
            "items": [
                {
                    "type": "cash_donation_pledge",
                    "outcome": "Success",
                    "pledgeId": "pledge-1",
                }
            ]
        }

        # Act
        receive_completed_daf_grants()

        # Assert
        grant = DafGrant.objects.get(id=grant_id)
        self.assertEqual(grant.status, DafGrant.Status.RECEIVED)

    def test_receive_rejects_cancelled_grant(self):
        """A grant cancelled after its pledge cannot be received."""
        # Arrange
        grant_id = self._post_grant().data["id"]
        self._confirm_grant(grant_id)
        self._post_action(self.donor, grant_id, "cancel")

        # Act
        response = self._post_action(self.moderator, grant_id, "receive")

        # Assert
        self.assertEqual(response.status_code, 409)
