from decimal import Decimal
from unittest.mock import Mock

from rest_framework.test import APITestCase

from organizations.models import NonprofitFundraiseLink, NonprofitOrg
from purchase.models import DafGrant
from purchase.services.daf_grant_service import DafGrantConflict, DafGrantService
from purchase.services.fundraise_notification_service import (
    FundraiseNotificationService,
)
from purchase.services.fundraise_service import FundraiseService
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import (
    PREREGISTRATION,
)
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
        NonprofitFundraiseLink.objects.create(
            fundraise=self.fundraise, nonprofit=nonprofit
        )
        self.donor = create_random_authenticated_user("daf_grant_donor")
        self.notification_service = Mock(spec=FundraiseNotificationService)
        self.service = DafGrantService(
            fundraise_service=FundraiseService(
                fundraise_notification_service=self.notification_service
            )
        )

    def _start_grant(self) -> DafGrant:
        """Start a $500 Fidelity grant from the donor."""
        return self.service.start_grant(
            self.donor, self.fundraise, 50000, DafGrant.Sponsor.FIDELITY_CHARITABLE
        )

    def test_create_opens_grant_with_reference_code(self):
        """Posting a gift opens a started grant with its fee and reference code."""
        # Arrange
        self.client.force_authenticate(self.donor)

        # Act
        response = self.client.post(
            "/api/daf_grant/",
            {
                "fundraise": self.fundraise.id,
                "amount_cents": 50000,
                "sponsor": DafGrant.Sponsor.VANGUARD_CHARITABLE,
            },
        )

        # Assert
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["status"], DafGrant.Status.STARTED)
        self.assertEqual(response.data["fee_cents"], 4500)
        self.assertRegex(response.data["reference_code"], r"^RH-[A-Z2-9]{6}$")

    def test_list_shows_moderators_only_their_own_grants(self):
        """The donor list stays private even for moderators."""
        # Arrange
        self._start_grant()
        self.client.force_authenticate(
            create_random_authenticated_user("daf_grant_moderator", moderator=True)
        )

        # Act
        response = self.client.get(f"/api/daf_grant/?fundraise={self.fundraise.id}")

        # Assert
        self.assertEqual(response.data["results"], [])

    def test_receive_grant_records_contribution(self):
        """Receiving a grant records its contribution and notifies the authors."""
        # Arrange
        grant = self.service.confirm_grant(self._start_grant())

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            grant = self.service.receive_grant(grant)

        # Assert
        self.assertEqual(grant.status, DafGrant.Status.RECEIVED)
        self.assertEqual(grant.contribution.amount_cents, 50000)
        self.assertEqual(grant.contribution.destination_org_id, "org-1")
        self.notification_service.notify_contribution_authors.assert_called_once()

    def test_receive_grant_rejects_cancelled_grant(self):
        """A cancelled grant cannot be received."""
        # Arrange
        grant = self.service.cancel_grant(self._start_grant())

        # Act / Assert
        with self.assertRaises(DafGrantConflict):
            self.service.receive_grant(grant)
