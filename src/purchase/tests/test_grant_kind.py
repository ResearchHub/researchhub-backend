from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from feed.models import FeedEntry
from feed.services.user_activity_service import UserActivityService
from note.services.grant_selection_service import selectable_grants
from notification.models import Notification
from purchase.models import (
    FundingPool,
    Grant,
    GrantApplication,
    Purchase,
    RscExchangeRate,
)
from purchase.related_models.constants.currency import USD
from purchase.services.fundraise_notification_service import (
    FundraiseNotificationService,
)
from purchase.services.grant_search_service import GrantSearchService
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
    QUESTION,
)
from search.documents.post import PostDocument
from user.tests.helpers import create_user

TITLE = "Does regular sauna use slow aging in people?"


class GrantKindTests(TestCase):
    """A question's pot reuses Grant, but must not show up as an RFP."""

    def setUp(self):
        cache.clear()
        RscExchangeRate.objects.create(rate=0.5, real_rate=0.5, target_currency=USD)
        self.owner = create_user(email="owner@example.com")
        self.viewer = create_user(email="viewer@example.com")
        self.rfp = self._grant(GRANT, Grant.Kind.RFP)
        self.question = self._grant(QUESTION, Grant.Kind.POOL_QUESTION)
        self.client = APIClient()
        self.client.force_authenticate(self.viewer)

    def _grant(self, document_type, kind):
        post = create_post(
            title=TITLE, created_by=self.owner, document_type=document_type
        )
        return Grant.objects.create(
            created_by=self.owner,
            unified_document=post.unified_document,
            amount=Decimal(1000),
            description=TITLE,
            status=Grant.OPEN,
            kind=kind,
        )

    def _post(self, grant):
        return grant.unified_document.posts.first()

    def test_grants_are_rfps_by_default(self):
        # Act
        grant = Grant(description="An RFP")

        # Assert
        self.assertEqual(grant.kind, Grant.Kind.RFP)

    def test_question_is_not_in_the_grant_api(self):
        # Act
        listed = self.client.get("/api/grant/").json()["results"]
        single = self.client.get(f"/api/grant/{self.question.id}/")

        # Assert
        self.assertEqual([grant["id"] for grant in listed], [self.rfp.id])
        self.assertEqual(single.status_code, 404)

    def test_question_adds_nothing_to_available_funding(self):
        # Act
        response = self.client.get("/api/grant/available_funding/")

        # Assert
        self.assertEqual(response.json()["available_funding_in_usd"], 1000)

    def test_question_is_not_found_by_grant_search_or_picker(self):
        # Act
        found = GrantSearchService().search(user=self.viewer, query="sauna")
        selectable = selectable_grants(self.viewer)

        # Assert
        self.assertEqual(found, [self.rfp])
        self.assertEqual(list(selectable), [self.rfp])

    def test_owning_only_a_question_does_not_make_a_funder(self):
        # Arrange
        self.rfp.delete()

        # Act
        response = self.client.get(f"/api/user/{self.owner.id}/")

        # Assert
        self.assertFalse(response.json().get("is_funder"))

    def test_question_is_not_an_involved_grant_document(self):
        # Act
        ids = UserActivityService().get_involved_document_ids(self.owner.id)

        # Assert
        self.assertIn(self.rfp.unified_document_id, ids)
        self.assertNotIn(self.question.unified_document_id, ids)

    def test_only_pool_documents_are_left_out_of_search(self):
        # Arrange
        plain = create_post(created_by=self.owner, document_type=QUESTION)

        # Act
        index = PostDocument()

        # Assert
        self.assertFalse(index.should_index_object(self._post(self.question)))
        self.assertTrue(index.should_index_object(self._post(self.rfp)))
        self.assertTrue(index.should_index_object(plain))

    def test_contributing_to_a_question_makes_no_feed_entry(self):
        # Arrange
        pool = FundingPool.objects.create(grant=self.question, created_by=self.owner)

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            Purchase.objects.create(
                user=self.viewer,
                item=pool,
                purchase_method=Purchase.OFF_CHAIN,
                purchase_type=Purchase.FUNDING_POOL_CONTRIBUTION,
                paid_status=Purchase.PAID,
                amount="10",
                rsc_usd_rate=0.5,
            )

        # Assert
        self.assertFalse(
            FeedEntry.objects.filter(
                unified_document=self.question.unified_document
            ).exists()
        )

    def test_question_receipt_goes_to_the_backer_only(self):
        # Arrange
        pool = FundingPool.objects.create(grant=self.question, created_by=self.owner)
        purchase = Purchase.objects.create(
            user=self.viewer,
            item=pool,
            purchase_method=Purchase.OFF_CHAIN,
            purchase_type=Purchase.FUNDING_POOL_CONTRIBUTION,
            paid_status=Purchase.PAID,
            amount="10",
            rsc_usd_rate=0.5,
        )
        emails = MagicMock()

        # Act
        FundraiseNotificationService(email_service=emails).notify_grant_authors(
            purchase.id
        )

        # Assert
        emails.send_message_email.assert_not_called()
        recipients, subject = emails.send_transactional_email.call_args.args[:2]
        self.assertEqual(recipients, [self.viewer.email])
        self.assertIn("a question", subject)
        self.assertNotIn("RFP", str(emails.send_transactional_email.call_args))

    def test_proposing_for_a_question_starts_no_rfp_side_effects(self):
        # Arrange
        proposal = create_post(created_by=self.viewer, document_type=PREREGISTRATION)

        # Act
        with (
            patch(
                "ai_peer_review.signals.auto_run_proposal_review_for_grant_application"
            ) as review,
            self.captureOnCommitCallbacks(execute=True),
        ):
            GrantApplication.objects.create(
                grant=self.question,
                preregistration_post=proposal,
                applicant=self.viewer,
            )

        # Assert
        review.delay.assert_not_called()
        self.assertFalse(
            Notification.objects.filter(
                notification_type=Notification.GRANT_APPLICATION_SUBMITTED
            ).exists()
        )

    def test_asker_cannot_edit_a_question_through_the_post_api(self):
        # Arrange
        post = self._post(self.question)
        self.client.force_authenticate(self.owner)

        # Act
        response = self.client.post(
            "/api/researchhubpost/",
            {
                "post_id": post.id,
                "title": "A completely different question than before?",
                "renderable_text": "x" * 60,
                "full_src": "x" * 60,
                "document_type": QUESTION,
            },
        )

        # Assert
        self.assertEqual(response.status_code, 409)
        post.refresh_from_db()
        self.assertEqual(post.title, TITLE)
