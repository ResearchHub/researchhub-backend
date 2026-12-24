"""How much a post's detail page loads from the database and from storage."""

from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from purchase.models import (
    Fundraise,
    Grant,
    GrantApplication,
    Purchase,
    UsdFundraiseContribution,
)
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from reputation.models import Escrow
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import (
    DISCUSSION,
    GRANT,
    PREREGISTRATION,
)
from user.tests.helpers import create_random_default_user


class GrantPostDetailQueryTests(APITestCase):
    def setUp(self):
        RscExchangeRate.objects.create(
            price_source="COIN_GECKO", rate=0.5, real_rate=0.5, target_currency="USD"
        )
        funder = create_random_default_user("funder")
        self.post = create_post(created_by=funder, document_type=GRANT)
        self.grant = Grant.objects.create(
            created_by=funder,
            unified_document=self.post.unified_document,
            amount=1000,
            currency="USD",
            organization="Org",
            description="Description",
            status=Grant.OPEN,
        )

    def _apply_with_two_contributors(self, name: str) -> None:
        applicant = create_random_default_user(name)
        proposal = create_post(created_by=applicant, document_type=PREREGISTRATION)
        fundraise = Fundraise.objects.create(
            created_by=applicant,
            unified_document=proposal.unified_document,
            goal_amount=1000,
            status=Fundraise.OPEN,
        )
        fundraise.escrow = Escrow.objects.create(
            created_by=applicant, hold_type=Escrow.FUNDRAISE, item=fundraise
        )
        fundraise.save()
        Purchase.objects.create(
            user=create_random_default_user(f"{name}_rsc"),
            content_type=ContentType.objects.get_for_model(Fundraise),
            object_id=fundraise.id,
            purchase_method=Purchase.OFF_CHAIN,
            purchase_type=Purchase.FUNDRAISE_CONTRIBUTION,
            paid_status=Purchase.PAID,
            amount="10",
        )
        UsdFundraiseContribution.objects.create(
            user=create_random_default_user(f"{name}_usd"),
            fundraise=fundraise,
            amount_cents=1000,
            origin_fund_id="fund",
            destination_org_id="org",
        )
        GrantApplication.objects.create(
            grant=self.grant, preregistration_post=proposal, applicant=applicant
        )

    def test_query_count_does_not_grow_with_applications(self):
        # Arrange
        url = f"/api/researchhubpost/{self.post.id}/"
        self._apply_with_two_contributors("first")
        self.client.get(url)  # Warm the content type and exchange rate caches.
        with CaptureQueriesContext(connection) as one_application:
            self.client.get(url)
        self._apply_with_two_contributors("second")
        self._apply_with_two_contributors("third")

        # Act
        with CaptureQueriesContext(connection) as three_applications:
            response = self.client.get(url)

        # Assert
        applications = response.data["grant"]["applications"]
        self.assertEqual(len(applications), 3)
        for application in applications:
            self.assertEqual(application["fundraise"]["contributors"]["total"], 2)
        self.assertEqual(len(three_applications), len(one_application))


class PostBodyLoadingTests(APITestCase):
    def setUp(self):
        author = create_random_default_user("body_author")
        self.post = create_post(created_by=author, document_type=DISCUSSION)
        self.post.discussion_src.save("body.txt", ContentFile(b"First body"))
        self.addCleanup(
            self.post.discussion_src.storage.delete, self.post.discussion_src.name
        )
        self.url = f"/api/researchhubpost/{self.post.id}/"

    def test_second_view_does_not_read_storage(self):
        # Arrange
        self.client.get(self.url)

        # Act
        with patch.object(
            default_storage, "open", wraps=default_storage.open
        ) as open_file:
            response = self.client.get(self.url)

        # Assert
        self.assertEqual(response.data["full_markdown"], "First body")
        open_file.assert_not_called()

    def test_edited_body_shows_at_once(self):
        # Arrange
        self.client.get(self.url)
        self.post.discussion_src.save("body.txt", ContentFile(b"Second body"))
        self.addCleanup(default_storage.delete, self.post.discussion_src.name)

        # Act
        response = self.client.get(self.url)

        # Assert
        self.assertEqual(response.data["full_markdown"], "Second body")
