import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import TestCase
from rest_framework.renderers import JSONRenderer
from rest_framework.test import APITestCase

from ai_peer_review.models import OverallRating, ProposalReview, Status
from ai_peer_review.serializers import ProposalReviewSerializer
from note.models import GrantSettings
from note.tests.helpers import create_note
from paper.tests.helpers import create_paper
from purchase.models import Fundraise, Grant, GrantApplication
from purchase.related_models.funding_pool_model import FundingPool
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from researchhub_access_group.models import Permission
from researchhub_document.helpers import create_post
from researchhub_document.models import (
    ResearchhubPost,
    ResearchhubUnifiedDocument,
    ResearchJourney,
)
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
    REGISTERED_REPORT,
)
from researchhub_document.serializers.researchhub_post_serializer import (
    ResearchhubPostSerializer,
)
from researchhub_document.services.journey_service import JourneyService
from researchhub_document.views.researchhub_post_views import (
    MIN_POST_BODY_LENGTH,
    MIN_POST_TITLE_LENGTH,
)
from review.models import Review
from user.constants.risk_score_constants import TRUSTED_THRESHOLD
from user.related_models.author_model import Author
from user.related_models.organization_model import Organization
from user.related_models.risk_score_model import RiskScore
from user.tests.helpers import (
    create_hub_editor,
    create_organization,
    create_random_default_user,
    make_user_verified,
)


class ViewTests(APITestCase):
    def setUp(self):
        # Create three users - an org admin, a member of the admin's org,
        # and a non-member:
        self.admin_user = create_random_default_user("admin")
        self.admin_author, _ = Author.objects.get_or_create(user=self.admin_user)
        self.member_user = create_random_default_user("member")
        self.member_author, _ = Author.objects.get_or_create(user=self.member_user)
        self.non_member = create_random_default_user("non_member")
        self.non_member_author, _ = Author.objects.get_or_create(user=self.non_member)

        # Make `member_user` a member of `admin_user`'s organization
        self.organization = Organization.objects.get(user_id=self.admin_user.id)
        Permission.objects.create(
            access_type="MEMBER",
            content_type=ContentType.objects.get_for_model(Organization),
            object_id=self.organization.id,
            user=self.member_user,
        )

        # Add exchange rate for fundraise tests
        RscExchangeRate.objects.create(rate=1.0)

        make_user_verified(self.admin_user)
        make_user_verified(self.member_user)
        make_user_verified(self.non_member)

    def test_unverified_user_can_create_post(self):
        unverified = create_random_default_user("unverified_no_verification")
        self.client.force_authenticate(unverified)
        response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "DISCUSSION",
                "created_by": unverified.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": "x" * MIN_POST_BODY_LENGTH,
                "title": "x" * MIN_POST_TITLE_LENGTH,
            },
        )
        self.assertEqual(response.status_code, 200)

    def test_unverified_user_can_update_own_post(self):
        unverified = create_random_default_user("unverified_owner")
        self.client.force_authenticate(unverified)
        create_resp = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "DISCUSSION",
                "created_by": unverified.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": "x" * MIN_POST_BODY_LENGTH,
                "title": "x" * MIN_POST_TITLE_LENGTH,
            },
        )
        self.assertEqual(create_resp.status_code, 200)
        post_id = create_resp.data["id"]
        update_resp = self.client.put(
            f"/api/researchhubpost/{post_id}/",
            {
                "post_id": post_id,
                "document_type": "DISCUSSION",
                "created_by": unverified.id,
                "full_src": "updated",
                "is_public": True,
                "renderable_text": "x" * MIN_POST_BODY_LENGTH,
                "title": "x" * MIN_POST_TITLE_LENGTH,
            },
        )
        self.assertEqual(update_resp.status_code, 200)

    def test_verified_user_can_create_and_update_post(self):
        verified = create_random_default_user("verified_creator")
        make_user_verified(verified)
        self.client.force_authenticate(verified)
        create_resp = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "DISCUSSION",
                "created_by": verified.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": "x" * MIN_POST_BODY_LENGTH,
                "title": "x" * MIN_POST_TITLE_LENGTH,
            },
        )
        self.assertEqual(create_resp.status_code, 200)
        post_id = create_resp.data["id"]
        update_resp = self.client.put(
            f"/api/researchhubpost/{post_id}/",
            {
                "post_id": post_id,
                "document_type": "DISCUSSION",
                "created_by": verified.id,
                "full_src": "updated",
                "is_public": True,
                "renderable_text": "x" * MIN_POST_BODY_LENGTH,
                "title": "x" * MIN_POST_TITLE_LENGTH,
            },
        )
        self.assertEqual(update_resp.status_code, 200)

    def test_unverified_user_can_list_and_retrieve_posts(self):
        unverified = create_random_default_user("unverified_reader")
        self.client.force_authenticate(unverified)
        list_resp = self.client.get("/api/researchhubpost/")
        self.assertEqual(list_resp.status_code, 200)
        post = create_post(created_by=self.admin_user, document_type=GRANT)
        retrieve_resp = self.client.get(f"/api/researchhubpost/{post.id}/")
        self.assertEqual(retrieve_resp.status_code, 200)

    def test_author_can_create_post(self):
        author = create_random_default_user("author")
        make_user_verified(author)
        self.client.force_authenticate(author)

        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "DISCUSSION",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": ("sufficiently long title. sufficiently long title."),
            },
        )

        self.assertEqual(doc_response.status_code, 200)

    def test_min_post_title_length(self):
        author = create_random_default_user("author")
        make_user_verified(author)
        self.client.force_authenticate(author)

        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "DISCUSSION",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": "body",
                "title": "short title",
            },
        )

        self.assertEqual(doc_response.status_code, 400)

    def test_min_post_body_length(self):
        author = create_random_default_user("author")
        make_user_verified(author)
        self.client.force_authenticate(author)

        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "DISCUSSION",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": "short body",
                "title": "long title long title long title",
            },
        )

        self.assertEqual(doc_response.status_code, 400)

    def test_user_can_create_post_with_multiple_authors(self):
        """Verify creating a post credits its authors in the submitted order."""
        # Arrange
        note = create_note(self.admin_user, self.organization)
        self.client.force_authenticate(self.admin_user)

        # Act
        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "authors": [self.member_author.id, self.admin_author.id],
                "created_by": self.admin_user.id,
                "document_type": "DISCUSSION",
                "full_src": "body",
                "is_public": True,
                "note_id": note[0].id,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": ("sufficiently long title. sufficiently long title."),
            },
        )

        # Assert
        self.assertEqual(doc_response.status_code, 200)
        post = ResearchhubPost.objects.get(id=doc_response.data["id"])
        self.assertEqual(post.ordered_authors, [self.member_author, self.admin_author])

    def test_returns_post_authors_in_byline_order(self):
        """Verify the post detail response lists authors in byline order."""
        # Arrange
        post = create_post(created_by=self.admin_user)
        post.reset_post_authors([self.member_author.id, self.admin_author.id])

        # Act
        response = self.client.get(f"/api/researchhubpost/{post.id}/")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [author["id"] for author in response.data["authors"]],
            [self.member_author.id, self.admin_author.id],
        )

    def test_user_can_create_post_with_non_members(self):
        note = create_note(self.admin_user, self.organization)

        self.client.force_authenticate(self.admin_user)

        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "authors": [self.admin_author.id, self.non_member_author.id],
                "created_by": self.admin_user.id,
                "document_type": "DISCUSSION",
                "full_src": "body",
                "is_public": True,
                "note_id": note[0].id,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": ("sufficiently long title. sufficiently long title."),
            },
        )

        self.assertEqual(doc_response.status_code, 200)

    def test_user_cannot_create_post_without_self_in_authors(self):
        # Arrange
        note = create_note(self.admin_user, self.organization)
        self.client.force_authenticate(self.admin_user)

        # Act
        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "authors": [self.member_author.id],
                "created_by": self.admin_user.id,
                "document_type": "DISCUSSION",
                "full_src": "body",
                "is_public": True,
                "note_id": note[0].id,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": ("sufficiently long title. sufficiently long title."),
            },
        )

        # Assert
        self.assertEqual(doc_response.status_code, 400)

    def test_author_can_update_post(self):
        note = create_note(self.admin_user, self.organization)

        self.client.force_authenticate(self.admin_user)

        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "DISCUSSION",
                "created_by": self.admin_user.id,
                "full_src": "body",
                "image": f"uploads/posts/users/{self.admin_user.id}/a/first.png",
                "is_public": True,
                "note_id": note[0].id,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": ("sufficiently long title. sufficiently long title."),
            },
        )

        self.assertEqual(doc_response.status_code, 200)

        updated_response = self.client.post(
            "/api/researchhubpost/",
            {
                "post_id": doc_response.data["id"],
                "document_type": "DISCUSSION",
                "created_by": self.admin_user.id,
                "full_src": "body",
                "image": f"uploads/posts/users/{self.admin_user.id}/b/second.png",
                "is_public": True,
                "title": "updated title. updated title. updated title.",
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
            },
        )

        self.assertEqual(
            updated_response.data["title"],
            "updated title. updated title. updated title.",
        )
        self.assertIn(
            f"uploads/posts/users/{self.admin_user.id}/b/second.png",
            updated_response.data["image_url"],
        )

    def test_author_can_update_post_with_non_members(self):
        """Verify updating a post recredits its authors in the submitted order."""
        # Arrange
        note = create_note(self.admin_user, self.organization)
        self.client.force_authenticate(self.admin_user)
        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "authors": [self.admin_author.id, self.non_member_author.id],
                "document_type": "DISCUSSION",
                "created_by": self.admin_user.id,
                "full_src": "body",
                "is_public": True,
                "note_id": note[0].id,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": ("sufficiently long title. sufficiently long title."),
            },
        )

        self.assertEqual(doc_response.status_code, 200)

        # Act
        updated_response = self.client.post(
            "/api/researchhubpost/",
            {
                "authors": [self.non_member_author.id, self.admin_author.id],
                "post_id": doc_response.data["id"],
                "document_type": "DISCUSSION",
                "created_by": self.admin_user.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": ("sufficiently long title. sufficiently long title."),
            },
        )

        # Assert
        self.assertEqual(updated_response.status_code, 200)
        post = ResearchhubPost.objects.get(id=doc_response.data["id"])
        self.assertEqual(
            post.ordered_authors, [self.non_member_author, self.admin_author]
        )

    def test_author_cannot_update_post_without_self_in_authors(self):
        # Arrange
        note = create_note(self.admin_user, self.organization)
        self.client.force_authenticate(self.admin_user)
        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "DISCUSSION",
                "created_by": self.admin_user.id,
                "full_src": "body",
                "is_public": True,
                "note_id": note[0].id,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": ("sufficiently long title. sufficiently long title."),
            },
        )
        self.assertEqual(doc_response.status_code, 200)

        # Act
        updated_response = self.client.post(
            "/api/researchhubpost/",
            {
                "authors": [self.member_author.id],
                "post_id": doc_response.data["id"],
                "document_type": "DISCUSSION",
                "created_by": self.admin_user.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": ("sufficiently long title. sufficiently long title."),
            },
        )

        # Assert
        self.assertEqual(updated_response.status_code, 400)

    def test_non_author_cannot_update_post(self):
        author = create_random_default_user("author")
        make_user_verified(author)
        self.client.force_authenticate(author)

        org = create_organization(author, "organization")
        note = create_note(author, org)

        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "DISCUSSION",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": ("sufficiently long title. sufficiently long title."),
                "note_id": note[0].id,
            },
        )

        non_author = create_random_default_user("non_author")
        self.client.force_authenticate(non_author)

        updated_response = self.client.post(
            "/api/researchhubpost/",
            {
                "post_id": doc_response.data["id"],
                "document_type": "DISCUSSION",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": ("sufficiently long title. sufficiently long title."),
            },
        )

        self.assertEqual(updated_response.status_code, 403)

    def _partial_update_post(self, post):
        return self.client.patch(
            f"/api/researchhubpost/{post.id}/",
            {
                "post_id": post.id,
                "document_type": "DISCUSSION",
                "full_src": "body",
                "renderable_text": "y" * MIN_POST_BODY_LENGTH,
                "title": "y" * MIN_POST_TITLE_LENGTH,
            },
            format="json",
        )

    def test_non_author_cannot_partially_update_post(self):
        # Arrange
        post = create_post(created_by=self.admin_user, title="Original title")
        self.client.force_authenticate(self.non_member)

        # Act
        response = self._partial_update_post(post)

        # Assert
        self.assertEqual(response.status_code, 403)
        post.refresh_from_db()
        self.assertEqual(post.title, "Original title")

    def test_author_can_partially_update_post(self):
        # Arrange
        post = create_post(created_by=self.admin_user, title="Original title")
        self.client.force_authenticate(self.admin_user)

        # Act
        response = self._partial_update_post(post)

        # Assert
        self.assertEqual(response.status_code, 200)
        post.refresh_from_db()
        self.assertEqual(post.title, "y" * MIN_POST_TITLE_LENGTH)

    def test_doi_not_assigned_on_publish(self):
        """DOIs are no longer assigned at publish time for any post type."""
        author = create_random_default_user("author")
        make_user_verified(author)
        self.client.force_authenticate(author)

        for document_type in ("DISCUSSION", "PREREGISTRATION"):
            doc_response = self.client.post(
                "/api/researchhubpost/",
                {
                    "assign_doi": True,
                    "document_type": document_type,
                    "created_by": author.id,
                    "full_src": "body",
                    "is_public": True,
                    "renderable_text": (
                        "sufficiently long body. sufficiently long body. "
                        "sufficiently long body. sufficiently long body. "
                        "sufficiently long body"
                    ),
                    "title": ("sufficiently long title. sufficiently long title."),
                },
            )

            self.assertEqual(doc_response.status_code, 200)
            self.assertIsNone(doc_response.data["doi"])

    def test_get_document_metadata(self):
        # Arrange
        self.client.force_authenticate(self.non_member)

        paper = create_paper(title="title1", uploaded_by=self.non_member)

        # Act
        response = self.client.get(
            f"/api/researchhub_unified_document/{paper.unified_document.id}/get_document_metadata/"
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id"], paper.unified_document.id)

    def test_fundraise_in_response_when_preregistration(self):
        author = create_random_default_user("author")
        make_user_verified(author)

        self.client.force_authenticate(author)

        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "PREREGISTRATION",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": ("sufficiently long title. sufficiently long title."),
                "fundraise_goal_amount": 1000,
            },
        )

        self.assertEqual(doc_response.status_code, 200)
        self.assertIsNotNone(doc_response.data["fundraise"])

    def test_fundraise_null_in_response_when_not_preregistration(self):
        author = create_random_default_user("author")
        make_user_verified(author)

        self.client.force_authenticate(author)

        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "DISCUSSION",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": ("sufficiently long title. sufficiently long title."),
            },
        )

        self.assertEqual(doc_response.status_code, 200)
        self.assertIsNone(doc_response.data["fundraise"])

    def test_grant_created_when_grant_amount_provided(self):
        """Test that a grant is created when grant_amount is provided"""
        author = create_random_default_user("author", moderator=True)
        make_user_verified(author)

        self.client.force_authenticate(author)

        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": "sufficiently long title. sufficiently long title.",
                "grant_amount": 50000,
                "grant_currency": "USD",
                "grant_organization": "Test Foundation",
                "grant_description": "Test grant for research",
            },
        )

        self.assertEqual(doc_response.status_code, 200)
        self.assertIsNotNone(doc_response.data["grant"])
        self.assertEqual(doc_response.data["grant"]["amount"]["usd"], 50000.0)
        self.assertEqual(doc_response.data["grant"]["organization"], "Test Foundation")
        self.assertEqual(
            doc_response.data["grant"]["description"], "Test grant for research"
        )
        self.assertEqual(doc_response.data["grant"]["status"], "PENDING")

    def test_trusted_author_grant_still_needs_moderator_approval(self):
        """An RFP from a trusted (high risk score) author still starts PENDING."""
        # Arrange
        author = create_random_default_user("trusted_rfp_author")
        RiskScore.objects.update_or_create(
            user=author, defaults={"score": TRUSTED_THRESHOLD}
        )
        self.client.force_authenticate(author)

        # Act
        response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "GRANT",
                "full_src": "body",
                "is_public": True,
                "renderable_text": "sufficiently long body. " * 5,
                "title": "sufficiently long title. sufficiently long title.",
                "grant_amount": 50000,
                "grant_currency": "USD",
                "grant_organization": "Test Foundation",
                "grant_description": "Test grant for research",
            },
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["grant"]["status"], Grant.PENDING)
        self.assertEqual(
            Grant.objects.get(id=response.data["grant"]["id"]).status, Grant.PENDING
        )

    def test_grant_null_when_no_grant_amount(self):
        """Test that grant is null when no grant_amount is provided"""
        author = create_random_default_user("author", moderator=True)
        make_user_verified(author)

        self.client.force_authenticate(author)

        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": "sufficiently long title. sufficiently long title.",
            },
        )

        self.assertEqual(doc_response.status_code, 200)
        self.assertIsNone(doc_response.data["grant"])

    def test_grant_publish_uses_draft_funding_mechanism_when_request_omits_it(self):
        """Draft note grant_settings.funding_mechanism is used when publishing."""
        # Arrange
        author = create_random_default_user("award_draft_author", moderator=True)
        make_user_verified(author)
        note, _ = create_note(author, organization=None)
        note.document_type = GRANT
        note.save(update_fields=["document_type"])
        GrantSettings.objects.create(note=note, funding_mechanism=Grant.AWARD)
        self.client.force_authenticate(author)

        # Act — no grant_funding_mechanism in the publish payload
        response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "note_id": note.id,
                "renderable_text": "x" * MIN_POST_BODY_LENGTH,
                "title": "x" * MIN_POST_TITLE_LENGTH,
                "grant_amount": 50000,
                "grant_currency": "USD",
                "grant_organization": "Award Foundation",
                "grant_description": "Award-style RFP from draft settings",
            },
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["grant"]["funding_mechanism"], Grant.AWARD)
        grant = Grant.objects.get(id=response.data["grant"]["id"])
        self.assertEqual(grant.funding_mechanism, Grant.AWARD)

    def test_grant_publish_request_funding_mechanism_overrides_draft(self):
        """Request grant_funding_mechanism wins over draft grant_settings."""
        # Arrange
        author = create_random_default_user("override_draft_author", moderator=True)
        make_user_verified(author)
        note, _ = create_note(author, organization=None)
        note.document_type = GRANT
        note.save(update_fields=["document_type"])
        GrantSettings.objects.create(note=note, funding_mechanism=Grant.AWARD)
        self.client.force_authenticate(author)

        # Act
        response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "note_id": note.id,
                "renderable_text": "x" * MIN_POST_BODY_LENGTH,
                "title": "x" * MIN_POST_TITLE_LENGTH,
                "grant_amount": 50000,
                "grant_currency": "USD",
                "grant_organization": "Funding Foundation",
                "grant_description": "Request overrides draft award setting",
                "grant_funding_mechanism": Grant.FUNDING,
            },
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["grant"]["funding_mechanism"], Grant.FUNDING)

    def test_grant_created_with_end_date(self):
        """Test that a grant can be created with an end date"""
        author = create_random_default_user("author", moderator=True)
        make_user_verified(author)
        end_date = datetime.now(UTC) + timedelta(days=30)

        self.client.force_authenticate(author)

        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": "sufficiently long title. sufficiently long title.",
                "grant_amount": 25000,
                "grant_organization": "Another Foundation",
                "grant_description": "Grant with deadline",
                "grant_end_date": end_date.isoformat(),
            },
        )

        self.assertEqual(doc_response.status_code, 200)
        self.assertIsNotNone(doc_response.data["grant"])
        self.assertEqual(doc_response.data["grant"]["amount"]["usd"], 25000.0)
        self.assertEqual(
            doc_response.data["grant"]["organization"], "Another Foundation"
        )
        self.assertIsNotNone(doc_response.data["grant"]["end_date"])

    def test_grant_creation_validation_error(self):
        """Test that grant creation fails with invalid data"""
        author = create_random_default_user("author", moderator=True)
        make_user_verified(author)

        self.client.force_authenticate(author)

        # Test with missing organization
        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": "sufficiently long title. sufficiently long title.",
                "grant_amount": 50000,
                "grant_description": "Test grant",
                # Missing grant_organization
            },
        )

        self.assertEqual(doc_response.status_code, 400)

    def test_grant_with_fundraise_both_created(self):
        """Test that both grant and fundraise can be created on the same post"""
        author = create_random_default_user("author", moderator=True)
        make_user_verified(author)

        self.client.force_authenticate(author)

        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "PREREGISTRATION",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": "sufficiently long title. sufficiently long title.",
                "fundraise_goal_amount": 10000,
                "grant_amount": 50000,
                "grant_organization": "Dual Foundation",
                "grant_description": "Grant with fundraise",
            },
        )

        self.assertEqual(doc_response.status_code, 200)
        self.assertIsNotNone(doc_response.data["fundraise"])
        self.assertIsNotNone(doc_response.data["grant"])
        self.assertEqual(doc_response.data["grant"]["amount"]["usd"], 50000.0)
        self.assertEqual(doc_response.data["grant"]["organization"], "Dual Foundation")

    def test_grants_included_in_get_document_metadata(self):
        """Test that grants are included in get_document_metadata endpoint"""
        user = create_random_default_user("grant_metadata_user", moderator=True)

        # Create a grant post
        post = create_post(created_by=user, document_type=GRANT)

        # Create a grant
        grant = Grant.objects.create(
            created_by=user,
            unified_document=post.unified_document,
            amount=Decimal("30000.00"),
            currency="USD",
            organization="Metadata Foundation",
            description="Grant for metadata research",
            status=Grant.OPEN,
        )

        self.client.force_authenticate(user)
        response = self.client.get(
            f"/api/researchhub_unified_document/{post.unified_document.id}/get_document_metadata/"
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("grant", response.data)
        self.assertEqual(response.data["grant"]["id"], grant.id)
        self.assertEqual(response.data["grant"]["amount"]["usd"], 30000.0)
        self.assertEqual(response.data["grant"]["organization"], "Metadata Foundation")

    def _grant_with_private_application(self):
        """Build a grant whose only application is a private preregistration.

        Returns (unified_document_id, private_preregistration_post_id).
        """
        owner = create_random_default_user("grant_owner")
        applicant = create_random_default_user("grant_applicant")

        grant_post = create_post(created_by=owner, document_type=GRANT)
        grant = Grant.objects.create(
            created_by=owner,
            unified_document=grant_post.unified_document,
            amount=Decimal("1000.00"),
            currency="USD",
            organization="Org",
            description="desc",
            status=Grant.OPEN,
        )

        private_post = create_post(
            title="Private proposal",
            created_by=applicant,
            document_type=PREREGISTRATION,
        )
        private_post.unified_document.is_public = False
        private_post.unified_document.save()

        GrantApplication.objects.create(
            grant=grant,
            preregistration_post=private_post,
            applicant=applicant,
        )
        return grant_post.unified_document.id, private_post.id

    def test_moderator_sees_private_application_in_document_metadata(self):
        """A moderator (not the grant owner) sees private proposals on the
        grant's post details page — get_document_metadata reuses the same
        moderator/editor rule as ResearchhubPost.visible_to.
        """
        unified_document_id, private_post_id = self._grant_with_private_application()
        moderator = create_random_default_user("grant_moderator", moderator=True)

        self.client.force_authenticate(moderator)
        response = self.client.get(
            f"/api/researchhub_unified_document/{unified_document_id}"
            "/get_document_metadata/"
        )

        self.assertEqual(response.status_code, 200)
        prereg_ids = [
            app["preregistration_post_id"]
            for app in response.data["grant"]["applications"]
        ]
        self.assertIn(private_post_id, prereg_ids)

    def test_outsider_does_not_see_private_application_in_document_metadata(self):
        """A non-owner, non-moderator viewer only sees public proposals."""
        unified_document_id, private_post_id = self._grant_with_private_application()
        outsider = create_random_default_user("grant_outsider")

        self.client.force_authenticate(outsider)
        response = self.client.get(
            f"/api/researchhub_unified_document/{unified_document_id}"
            "/get_document_metadata/"
        )

        self.assertEqual(response.status_code, 200)
        prereg_ids = [
            app["preregistration_post_id"]
            for app in response.data["grant"]["applications"]
        ]
        self.assertNotIn(private_post_id, prereg_ids)

    def test_pending_paper_metadata_hidden_from_public(self):
        """A paper awaiting moderation is not publicly viewable via a direct
        link; only the uploader and moderators can load its document metadata.
        """
        uploader = create_random_default_user("paper_uploader")
        pending_paper = create_paper(title="Pending paper", uploaded_by=uploader)
        pending_paper.unified_document.status = ResearchhubUnifiedDocument.PENDING
        pending_paper.unified_document.save(update_fields=["status"])

        metadata_url = (
            f"/api/researchhub_unified_document/{pending_paper.unified_document_id}"
            "/get_document_metadata/"
        )

        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(metadata_url).status_code, 403)

        outsider = create_random_default_user("paper_outsider")
        self.client.force_authenticate(outsider)
        self.assertEqual(self.client.get(metadata_url).status_code, 403)

        self.client.force_authenticate(uploader)
        self.assertEqual(self.client.get(metadata_url).status_code, 200)

        moderator = create_random_default_user("paper_metadata_mod", moderator=True)
        self.client.force_authenticate(moderator)
        self.assertEqual(self.client.get(metadata_url).status_code, 200)

    def test_grant_update_existing_grant(self):
        """Test that an existing grant can be updated when updating a post"""
        author = create_random_default_user("author", moderator=True)
        make_user_verified(author)

        self.client.force_authenticate(author)

        # Create initial post with grant
        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": "sufficiently long title. sufficiently long title.",
                "grant_amount": 50000,
                "grant_currency": "USD",
                "grant_organization": "Original Foundation",
                "grant_description": "Original grant description",
            },
        )

        self.assertEqual(doc_response.status_code, 200)
        self.assertIsNotNone(doc_response.data["grant"])
        original_grant_id = doc_response.data["grant"]["id"]

        # Update the post with new grant information
        updated_response = self.client.post(
            "/api/researchhubpost/",
            {
                "post_id": doc_response.data["id"],
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "updated body",
                "is_public": True,
                "renderable_text": (
                    "updated sufficiently long body. updated sufficiently long body. "
                    "updated sufficiently long body. updated sufficiently long body. "
                    "updated sufficiently long body"
                ),
                "title": (
                    "updated sufficiently long title. updated sufficiently long title."
                ),
                "grant_amount": 75000,
                "grant_currency": "USD",
                "grant_organization": "Updated Foundation",
                "grant_description": "Updated grant description",
            },
        )

        self.assertEqual(updated_response.status_code, 200)
        self.assertIsNotNone(updated_response.data["grant"])

        # Verify the same grant was updated, not a new one created
        self.assertEqual(updated_response.data["grant"]["id"], original_grant_id)
        self.assertEqual(updated_response.data["grant"]["amount"]["usd"], 75000.0)
        self.assertEqual(
            updated_response.data["grant"]["organization"], "Updated Foundation"
        )
        self.assertEqual(
            updated_response.data["grant"]["description"], "Updated grant description"
        )

        # Verify only one grant exists in database
        grants_count = Grant.objects.filter(
            unified_document=doc_response.data["unified_document_id"]
        ).count()
        self.assertEqual(grants_count, 1)

    def test_grant_create_new_grant_during_update(self):
        """Test that grants cannot be created during updates (only at post creation)"""
        author = create_random_default_user("author", moderator=True)
        make_user_verified(author)

        self.client.force_authenticate(author)

        # Create initial post without grant
        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": "sufficiently long title. sufficiently long title.",
            },
        )

        self.assertEqual(doc_response.status_code, 200)
        self.assertIsNone(doc_response.data["grant"])

        # Try to update the post with grant information - should NOT create a grant
        updated_response = self.client.post(
            "/api/researchhubpost/",
            {
                "post_id": doc_response.data["id"],
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "updated body",
                "is_public": True,
                "renderable_text": (
                    "updated sufficiently long body. updated sufficiently long body. "
                    "updated sufficiently long body. updated sufficiently long body. "
                    "updated sufficiently long body"
                ),
                "title": (
                    "updated sufficiently long title. updated sufficiently long title."
                ),
                "grant_amount": 60000,
                "grant_currency": "USD",
                "grant_organization": "New Foundation",
                "grant_description": "New grant description",
            },
        )

        self.assertEqual(updated_response.status_code, 200)
        # Grant should remain None because we don't create grants during updates
        self.assertIsNone(updated_response.data["grant"])

        # Verify no grant was created in database
        grants_count = Grant.objects.filter(
            unified_document=doc_response.data["unified_document_id"]
        ).count()
        self.assertEqual(grants_count, 0)

    def test_grant_preserve_existing_grant_when_no_grant_data(self):
        """
        Test that existing grant is preserved when no grant data is provided in update
        """
        author = create_random_default_user("author", moderator=True)
        make_user_verified(author)

        self.client.force_authenticate(author)

        # Create initial post with grant
        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": "sufficiently long title. sufficiently long title.",
                "grant_amount": 40000,
                "grant_currency": "USD",
                "grant_organization": "Preserve Foundation",
                "grant_description": "Grant to be preserved",
            },
        )

        self.assertEqual(doc_response.status_code, 200)
        self.assertIsNotNone(doc_response.data["grant"])
        original_grant_data = doc_response.data["grant"]

        # Update the post WITHOUT grant information
        updated_response = self.client.post(
            "/api/researchhubpost/",
            {
                "post_id": doc_response.data["id"],
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "updated body",
                "is_public": True,
                "renderable_text": (
                    "updated sufficiently long body. updated sufficiently long body. "
                    "updated sufficiently long body. updated sufficiently long body. "
                    "updated sufficiently long body"
                ),
                "title": (
                    "updated sufficiently long title. updated sufficiently long title."
                ),
                # No grant_amount or other grant fields
            },
        )

        self.assertEqual(updated_response.status_code, 200)
        self.assertIsNotNone(updated_response.data["grant"])

        # Verify grant data is preserved
        self.assertEqual(
            updated_response.data["grant"]["id"], original_grant_data["id"]
        )
        self.assertEqual(updated_response.data["grant"]["amount"]["usd"], 40000.0)
        self.assertEqual(
            updated_response.data["grant"]["organization"], "Preserve Foundation"
        )
        self.assertEqual(
            updated_response.data["grant"]["description"], "Grant to be preserved"
        )

    def test_grant_funding_mechanism_is_ignored_on_update(self):
        """A later mechanism value does not change the mechanism set at creation."""
        # Arrange
        author = create_random_default_user("mechanism_update_author", moderator=True)
        make_user_verified(author)
        self.client.force_authenticate(author)
        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": "x" * MIN_POST_BODY_LENGTH,
                "title": "x" * MIN_POST_TITLE_LENGTH,
                "grant_amount": 40000,
                "grant_currency": "USD",
                "grant_organization": "Mechanism Foundation",
                "grant_description": "Grant mechanism update",
            },
        )
        self.assertEqual(doc_response.status_code, 200)
        grant_id = doc_response.data["grant"]["id"]
        self.assertEqual(doc_response.data["grant"]["funding_mechanism"], Grant.FUNDING)

        # Act
        updated_response = self.client.post(
            "/api/researchhubpost/",
            {
                "post_id": doc_response.data["id"],
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "updated body",
                "is_public": True,
                "renderable_text": "x" * MIN_POST_BODY_LENGTH,
                "title": "x" * MIN_POST_TITLE_LENGTH,
                "grant_funding_mechanism": Grant.AWARD,
            },
        )

        # Assert
        self.assertEqual(updated_response.status_code, 200)
        self.assertEqual(updated_response.data["grant"]["id"], grant_id)
        self.assertEqual(
            updated_response.data["grant"]["funding_mechanism"], Grant.FUNDING
        )
        self.assertEqual(updated_response.data["grant"]["amount"]["usd"], 40000.0)
        grant = Grant.objects.get(id=grant_id)
        self.assertEqual(grant.funding_mechanism, Grant.FUNDING)
        self.assertEqual(grant.amount, Decimal("40000.00"))

    def test_invalid_grant_funding_mechanism_is_ignored_on_update(self):
        """An invalid mechanism does not block the update or change the grant."""
        # Arrange
        author = create_random_default_user("bad_mechanism_author", moderator=True)
        make_user_verified(author)
        self.client.force_authenticate(author)
        original_title = "x" * MIN_POST_TITLE_LENGTH
        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": "x" * MIN_POST_BODY_LENGTH,
                "title": original_title,
                "grant_amount": 40000,
                "grant_currency": "USD",
                "grant_organization": "Mechanism Foundation",
                "grant_description": "Grant mechanism validation",
            },
        )
        self.assertEqual(doc_response.status_code, 200)
        post_id = doc_response.data["id"]
        grant_id = doc_response.data["grant"]["id"]

        for invalid, with_amount in (("", False), ("NOT_A_MECHANISM", True)):
            with self.subTest(invalid=invalid, with_amount=with_amount):
                payload = {
                    "post_id": post_id,
                    "document_type": "GRANT",
                    "created_by": author.id,
                    "full_src": "updated body",
                    "is_public": True,
                    "renderable_text": "y" * MIN_POST_BODY_LENGTH,
                    "title": "y" * MIN_POST_TITLE_LENGTH,
                    "grant_funding_mechanism": invalid,
                }
                if with_amount:
                    payload.update(
                        {
                            "grant_amount": 45000,
                            "grant_currency": "USD",
                            "grant_organization": "Mechanism Foundation",
                            "grant_description": "Grant mechanism validation",
                        }
                    )

                # Act
                updated_response = self.client.post("/api/researchhubpost/", payload)

                # Assert
                self.assertEqual(updated_response.status_code, 200)
                grant = Grant.objects.get(id=grant_id)
                self.assertEqual(grant.funding_mechanism, Grant.FUNDING)
                if with_amount:
                    expected_amount = Decimal("45000.00")
                else:
                    expected_amount = Decimal("40000.00")
                self.assertEqual(grant.amount, expected_amount)

    def test_grant_update_with_end_date(self):
        """Test that grant end date can be updated"""
        author = create_random_default_user("author", moderator=True)
        make_user_verified(author)
        initial_end_date = datetime.now(UTC) + timedelta(days=30)
        updated_end_date = datetime.now(UTC) + timedelta(days=60)

        self.client.force_authenticate(author)

        # Create initial post with grant and end date
        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": "sufficiently long title. sufficiently long title.",
                "grant_amount": 45000,
                "grant_organization": "Date Foundation",
                "grant_description": "Grant with end date",
                "grant_end_date": initial_end_date.isoformat(),
            },
        )

        self.assertEqual(doc_response.status_code, 200)
        self.assertIsNotNone(doc_response.data["grant"]["end_date"])

        # Update with new end date
        updated_response = self.client.post(
            "/api/researchhubpost/",
            {
                "post_id": doc_response.data["id"],
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "updated body",
                "is_public": True,
                "renderable_text": (
                    "updated sufficiently long body. updated sufficiently long body. "
                    "updated sufficiently long body. updated sufficiently long body. "
                    "updated sufficiently long body"
                ),
                "title": (
                    "updated sufficiently long title. updated sufficiently long title."
                ),
                "grant_amount": 45000,
                "grant_organization": "Date Foundation",
                "grant_description": "Grant with updated end date",
                "grant_end_date": updated_end_date.isoformat(),
            },
        )

        self.assertEqual(updated_response.status_code, 200)
        self.assertIsNotNone(updated_response.data["grant"]["end_date"])

        # Verify end date was updated
        grant = Grant.objects.get(id=updated_response.data["grant"]["id"])
        self.assertEqual(
            grant.end_date.replace(microsecond=0),
            updated_end_date.replace(microsecond=0),
        )

    def test_grant_update_validation_error(self):
        """Test that grant update fails with invalid data"""
        author = create_random_default_user("author", moderator=True)
        make_user_verified(author)

        self.client.force_authenticate(author)

        # Create initial post with grant
        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": "sufficiently long title. sufficiently long title.",
                "grant_amount": 50000,
                "grant_organization": "Test Foundation",
                "grant_description": "Test grant",
            },
        )

        self.assertEqual(doc_response.status_code, 200)

        # Try to update with invalid grant data (missing organization)
        updated_response = self.client.post(
            "/api/researchhubpost/",
            {
                "post_id": doc_response.data["id"],
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "updated body",
                "is_public": True,
                "renderable_text": (
                    "updated sufficiently long body. updated sufficiently long body. "
                    "updated sufficiently long body. updated sufficiently long body. "
                    "updated sufficiently long body"
                ),
                "title": (
                    "updated sufficiently long title. updated sufficiently long title."
                ),
                "grant_amount": 60000,
                "grant_description": "Updated grant description",
                # Missing grant_organization
            },
        )

        self.assertEqual(updated_response.status_code, 400)

    def test_grant_update_with_null_fields(self):
        """
        Test that grant fields can be updated to null/empty values where appropriate
        """
        author = create_random_default_user("author", moderator=True)
        make_user_verified(author)

        self.client.force_authenticate(author)

        # Create initial post with grant including end date
        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": "sufficiently long title. sufficiently long title.",
                "grant_amount": 50000,
                "grant_organization": "Test Foundation",
                "grant_description": "Test grant with end date",
                "grant_end_date": (datetime.now(UTC) + timedelta(days=30)).isoformat(),
            },
        )

        self.assertEqual(doc_response.status_code, 200)
        self.assertIsNotNone(doc_response.data["grant"]["end_date"])

        # Update grant removing the end date
        updated_response = self.client.post(
            "/api/researchhubpost/",
            {
                "post_id": doc_response.data["id"],
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "updated body",
                "is_public": True,
                "renderable_text": (
                    "updated sufficiently long body. updated sufficiently long body. "
                    "updated sufficiently long body. updated sufficiently long body. "
                    "updated sufficiently long body"
                ),
                "title": (
                    "updated sufficiently long title. updated sufficiently long title."
                ),
                "grant_amount": 50000,
                "grant_organization": "Test Foundation",
                "grant_description": "Test grant without end date",
                # No grant_end_date
            },
        )

        self.assertEqual(updated_response.status_code, 200)

        # Verify end date was set to None
        grant = Grant.objects.get(id=updated_response.data["grant"]["id"])
        self.assertIsNone(grant.end_date)

    def test_grant_created_with_contacts(self):
        """Test that a grant can be created with contact users"""
        author = create_random_default_user("author", moderator=True)
        make_user_verified(author)
        contact1 = create_random_default_user("contact1")
        contact2 = create_random_default_user("contact2")

        self.client.force_authenticate(author)

        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": "sufficiently long title. sufficiently long title.",
                "grant_amount": 50000,
                "grant_currency": "USD",
                "grant_organization": "Contact Foundation",
                "grant_description": "Grant with contacts",
                "grant_contacts": [contact1.id, contact2.id],
            },
        )

        self.assertEqual(doc_response.status_code, 200)
        self.assertIsNotNone(doc_response.data["grant"])

        # Verify contacts are included in response
        grant_data = doc_response.data["grant"]
        self.assertEqual(len(grant_data["contacts"]), 2)
        contact_ids = [contact["id"] for contact in grant_data["contacts"]]
        self.assertIn(contact1.id, contact_ids)
        self.assertIn(contact2.id, contact_ids)

        # Verify contacts are saved in database
        grant = Grant.objects.get(id=grant_data["id"])
        self.assertEqual(grant.contacts.count(), 2)
        self.assertTrue(grant.contacts.filter(id=contact1.id).exists())
        self.assertTrue(grant.contacts.filter(id=contact2.id).exists())

    def test_grant_update_add_contacts(self):
        """Test that contacts can be added to an existing grant"""
        author = create_random_default_user("author", moderator=True)
        make_user_verified(author)
        contact1 = create_random_default_user("contact1")
        contact2 = create_random_default_user("contact2")

        self.client.force_authenticate(author)

        # Create initial grant without contacts
        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": "sufficiently long title. sufficiently long title.",
                "grant_amount": 40000,
                "grant_organization": "Update Foundation",
                "grant_description": "Grant to add contacts",
            },
        )

        self.assertEqual(doc_response.status_code, 200)
        original_grant_id = doc_response.data["grant"]["id"]
        self.assertEqual(len(doc_response.data["grant"]["contacts"]), 0)

        # Update to add contacts
        updated_response = self.client.post(
            "/api/researchhubpost/",
            {
                "post_id": doc_response.data["id"],
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "updated body",
                "is_public": True,
                "renderable_text": (
                    "updated sufficiently long body. updated sufficiently "
                    "long body. updated sufficiently long body. updated "
                    "sufficiently long body. updated sufficiently long body"
                ),
                "title": "updated title. updated title. updated title.",
                "grant_amount": 40000,
                "grant_organization": "Update Foundation",
                "grant_description": "Grant with added contacts",
                "grant_contacts": [contact1.id, contact2.id],
            },
        )

        self.assertEqual(updated_response.status_code, 200)
        self.assertEqual(updated_response.data["grant"]["id"], original_grant_id)

        # Verify contacts were added
        grant_data = updated_response.data["grant"]
        self.assertEqual(len(grant_data["contacts"]), 2)
        contact_ids = [contact["id"] for contact in grant_data["contacts"]]
        self.assertIn(contact1.id, contact_ids)
        self.assertIn(contact2.id, contact_ids)

        # Verify in database
        grant = Grant.objects.get(id=original_grant_id)
        self.assertEqual(grant.contacts.count(), 2)

    def test_grant_update_remove_contacts(self):
        """Test that contacts can be removed from an existing grant"""
        author = create_random_default_user("author", moderator=True)
        make_user_verified(author)
        contact1 = create_random_default_user("contact1")
        contact2 = create_random_default_user("contact2")

        self.client.force_authenticate(author)

        # Create initial grant with contacts
        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": "sufficiently long title. sufficiently long title.",
                "grant_amount": 35000,
                "grant_organization": "Remove Foundation",
                "grant_description": "Grant to remove contacts",
                "grant_contacts": [contact1.id, contact2.id],
            },
        )

        self.assertEqual(doc_response.status_code, 200)
        original_grant_id = doc_response.data["grant"]["id"]
        self.assertEqual(len(doc_response.data["grant"]["contacts"]), 2)

        # Update to remove contacts by providing empty list
        updated_response = self.client.post(
            "/api/researchhubpost/",
            {
                "post_id": doc_response.data["id"],
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "updated body",
                "is_public": True,
                "renderable_text": (
                    "updated sufficiently long body. updated sufficiently "
                    "long body. updated sufficiently long body. updated "
                    "sufficiently long body. updated sufficiently long body"
                ),
                "title": "updated title. updated title. updated title.",
                "grant_amount": 35000,
                "grant_organization": "Remove Foundation",
                "grant_description": "Grant with removed contacts",
                "grant_contacts": [],
            },
        )

        self.assertEqual(updated_response.status_code, 200)
        self.assertEqual(updated_response.data["grant"]["id"], original_grant_id)

        # Verify contacts were removed
        grant_data = updated_response.data["grant"]
        self.assertEqual(len(grant_data["contacts"]), 0)

        # Verify in database
        grant = Grant.objects.get(id=original_grant_id)
        self.assertEqual(grant.contacts.count(), 0)

    def test_grant_update_change_contacts(self):
        """Test that contacts can be changed in an existing grant"""
        author = create_random_default_user("author", moderator=True)
        make_user_verified(author)
        contact1 = create_random_default_user("contact1")
        contact2 = create_random_default_user("contact2")
        contact3 = create_random_default_user("contact3")

        self.client.force_authenticate(author)

        # Create initial grant with contacts
        doc_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body. sufficiently long body. "
                    "sufficiently long body"
                ),
                "title": "sufficiently long title. sufficiently long title.",
                "grant_amount": 45000,
                "grant_organization": "Change Foundation",
                "grant_description": "Grant to change contacts",
                "grant_contacts": [contact1.id, contact2.id],
            },
        )

        self.assertEqual(doc_response.status_code, 200)
        original_grant_id = doc_response.data["grant"]["id"]
        self.assertEqual(len(doc_response.data["grant"]["contacts"]), 2)

        # Update to change contacts
        updated_response = self.client.post(
            "/api/researchhubpost/",
            {
                "post_id": doc_response.data["id"],
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "updated body",
                "is_public": True,
                "renderable_text": (
                    "updated sufficiently long body. updated sufficiently "
                    "long body. updated sufficiently long body. updated "
                    "sufficiently long body. updated sufficiently long body"
                ),
                "title": "updated title. updated title. updated title.",
                "grant_amount": 45000,
                "grant_organization": "Change Foundation",
                "grant_description": "Grant with changed contacts",
                "grant_contacts": [contact2.id, contact3.id],
            },
        )

        self.assertEqual(updated_response.status_code, 200)
        self.assertEqual(updated_response.data["grant"]["id"], original_grant_id)

        # Verify contacts were changed
        grant_data = updated_response.data["grant"]
        self.assertEqual(len(grant_data["contacts"]), 2)
        contact_ids = [contact["id"] for contact in grant_data["contacts"]]
        self.assertIn(contact2.id, contact_ids)  # contact2 remains
        self.assertIn(contact3.id, contact_ids)  # contact3 was added
        self.assertNotIn(contact1.id, contact_ids)  # contact1 was removed

        # Verify in database
        grant = Grant.objects.get(id=original_grant_id)
        self.assertEqual(grant.contacts.count(), 2)
        self.assertTrue(grant.contacts.filter(id=contact2.id).exists())
        self.assertTrue(grant.contacts.filter(id=contact3.id).exists())
        self.assertFalse(grant.contacts.filter(id=contact1.id).exists())

    def test_get_queryset_filters_by_document_type(self):
        """Test that the get_queryset method filters posts by document_type parameter"""
        author = create_random_default_user("author")
        make_user_verified(author)

        self.client.force_authenticate(author)

        # Create posts with different document types
        discussion_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "DISCUSSION",
                "created_by": author.id,
                "full_src": "discussion body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long discussion body. sufficiently long "
                    "discussion body. sufficiently long discussion body."
                ),
                "title": "Discussion Post Title - Long Enough",
            },
        )

        question_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "QUESTION",
                "created_by": author.id,
                "full_src": "question body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long question body. sufficiently long "
                    "question body. sufficiently long question body."
                ),
                "title": "Question Post Title - Long Enough",
            },
        )

        preregistration_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "PREREGISTRATION",
                "created_by": author.id,
                "full_src": "preregistration body",
                "is_public": True,
                "renderable_text": (
                    "sufficiently long preregistration body. sufficiently long "
                    "preregistration body. sufficiently long preregistration body."
                ),
                "title": "Preregistration Post Title - Long Enough",
            },
        )

        self.assertEqual(discussion_response.status_code, 200)
        self.assertEqual(question_response.status_code, 200)
        self.assertEqual(preregistration_response.status_code, 200)

        # Test filtering by DISCUSSION document_type
        discussion_filter_response = self.client.get(
            "/api/researchhubpost/?document_type=DISCUSSION"
        )
        self.assertEqual(discussion_filter_response.status_code, 200)
        discussion_results = discussion_filter_response.data["results"]

        # Should only return the discussion post
        self.assertEqual(len(discussion_results), 1)
        self.assertEqual(discussion_results[0]["document_type"], "DISCUSSION")
        self.assertEqual(discussion_results[0]["id"], discussion_response.data["id"])

        # Test filtering by QUESTION document_type
        question_filter_response = self.client.get(
            "/api/researchhubpost/?document_type=QUESTION"
        )
        self.assertEqual(question_filter_response.status_code, 200)
        question_results = question_filter_response.data["results"]

        # Should only return the question post
        self.assertEqual(len(question_results), 1)
        self.assertEqual(question_results[0]["document_type"], "QUESTION")
        self.assertEqual(question_results[0]["id"], question_response.data["id"])

        # Test filtering by PREREGISTRATION document_type
        preregistration_filter_response = self.client.get(
            "/api/researchhubpost/?document_type=PREREGISTRATION"
        )
        self.assertEqual(preregistration_filter_response.status_code, 200)
        preregistration_results = preregistration_filter_response.data["results"]

        # Should only return the preregistration post
        self.assertEqual(len(preregistration_results), 1)
        self.assertEqual(preregistration_results[0]["document_type"], "PREREGISTRATION")
        self.assertEqual(
            preregistration_results[0]["id"], preregistration_response.data["id"]
        )

        # Test that without filter, all posts are returned
        all_posts_response = self.client.get("/api/researchhubpost/")
        self.assertEqual(all_posts_response.status_code, 200)
        all_results = all_posts_response.data["results"]

        # Should return all three posts (plus any from other tests)
        self.assertGreaterEqual(len(all_results), 3)

        # Verify our three posts are all present
        post_ids = [post["id"] for post in all_results]
        self.assertIn(discussion_response.data["id"], post_ids)
        self.assertIn(question_response.data["id"], post_ids)
        self.assertIn(preregistration_response.data["id"], post_ids)

        # Test filtering by non-existent document_type
        empty_filter_response = self.client.get(
            "/api/researchhubpost/?document_type=NONEXISTENT"
        )
        self.assertEqual(empty_filter_response.status_code, 200)
        empty_results = empty_filter_response.data["results"]

        # Should return no posts
        self.assertEqual(len(empty_results), 0)

    def _long_body(self):
        return (
            "sufficiently long body. sufficiently long body. "
            "sufficiently long body. sufficiently long body. "
            "sufficiently long body"
        )

    def _long_title(self):
        return "sufficiently long title. sufficiently long title."

    def test_hub_editor_can_update_another_users_proposal(self):
        # Arrange
        author = create_random_default_user("proposal_owner")
        make_user_verified(author)
        editor, _hub = create_hub_editor("proposal_editor", "Proposal Editor Hub")
        make_user_verified(editor)

        self.client.force_authenticate(author)
        create_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "PREREGISTRATION",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": self._long_body(),
                "title": self._long_title(),
                "fundraise_goal_amount": 1000,
            },
        )
        self.assertEqual(create_response.status_code, 200)

        # Act
        self.client.force_authenticate(editor)
        update_response = self.client.post(
            "/api/researchhubpost/",
            {
                "post_id": create_response.data["id"],
                "document_type": "PREREGISTRATION",
                "created_by": author.id,
                "full_src": "updated body",
                "is_public": True,
                "renderable_text": self._long_body(),
                "title": "updated sufficiently long title. updated title.",
            },
        )

        # Assert
        self.assertEqual(update_response.status_code, 200)
        self.assertEqual(
            update_response.data["title"],
            "updated sufficiently long title. updated title.",
        )

    def test_outsider_still_cannot_update_proposal(self):
        # Arrange
        author = create_random_default_user("proposal_owner2")
        make_user_verified(author)
        outsider = create_random_default_user("proposal_outsider")
        make_user_verified(outsider)

        self.client.force_authenticate(author)
        create_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "PREREGISTRATION",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": self._long_body(),
                "title": self._long_title(),
                "fundraise_goal_amount": 1000,
            },
        )
        self.assertEqual(create_response.status_code, 200)

        # Act
        self.client.force_authenticate(outsider)
        update_response = self.client.post(
            "/api/researchhubpost/",
            {
                "post_id": create_response.data["id"],
                "document_type": "PREREGISTRATION",
                "created_by": author.id,
                "full_src": "updated body",
                "is_public": True,
                "renderable_text": self._long_body(),
                "title": "updated sufficiently long title. updated title.",
            },
        )

        # Assert
        self.assertEqual(update_response.status_code, 403)

    def test_hub_editor_can_update_proposal_fundraise_goal(self):
        # Arrange
        author = create_random_default_user("goal_owner")
        make_user_verified(author)
        editor, _hub = create_hub_editor("goal_editor", "Goal Editor Hub")
        make_user_verified(editor)

        self.client.force_authenticate(author)
        create_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "PREREGISTRATION",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": self._long_body(),
                "title": self._long_title(),
                "fundraise_goal_amount": 1000,
            },
        )
        self.assertEqual(create_response.status_code, 200)
        fundraise = Fundraise.objects.get(
            unified_document_id=create_response.data["unified_document_id"]
        )
        fundraise.escrow.amount_holding = 100
        fundraise.escrow.save(update_fields=["amount_holding"])
        original_holding = fundraise.escrow.amount_holding

        # Act
        self.client.force_authenticate(editor)
        increase_response = self.client.post(
            "/api/researchhubpost/",
            {
                "post_id": create_response.data["id"],
                "document_type": "PREREGISTRATION",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": self._long_body(),
                "title": self._long_title(),
                "fundraise_goal_amount": 2000,
            },
        )
        decrease_response = self.client.post(
            "/api/researchhubpost/",
            {
                "post_id": create_response.data["id"],
                "document_type": "PREREGISTRATION",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": self._long_body(),
                "title": self._long_title(),
                "fundraise_goal_amount": 50,
            },
        )

        # Assert
        self.assertEqual(increase_response.status_code, 200)
        self.assertEqual(
            increase_response.data["fundraise"]["goal_amount"]["usd"], 2000
        )
        self.assertEqual(decrease_response.status_code, 200)
        self.assertEqual(decrease_response.data["fundraise"]["goal_amount"]["usd"], 50)
        fundraise.refresh_from_db()
        fundraise.escrow.refresh_from_db()
        self.assertEqual(fundraise.goal_amount, Decimal("50.00"))
        self.assertEqual(fundraise.status, Fundraise.OPEN)
        self.assertEqual(fundraise.escrow.amount_holding, original_holding)

    def test_create_proposal_rejects_goal_too_large_to_store(self):
        # Arrange
        author = create_random_default_user("large_goal_owner")
        make_user_verified(author)
        self.client.force_authenticate(author)
        payload = {
            "document_type": "PREREGISTRATION",
            "created_by": author.id,
            "full_src": "body",
            "is_public": True,
            "renderable_text": self._long_body(),
            "title": self._long_title(),
        }

        # Act
        too_large_response = self.client.post(
            "/api/researchhubpost/",
            {**payload, "fundraise_goal_amount": 1_000_000_000},
        )
        largest_response = self.client.post(
            "/api/researchhubpost/",
            {**payload, "fundraise_goal_amount": "999999999.99"},
        )

        # Assert
        self.assertEqual(too_large_response.status_code, 400)
        self.assertIn("goal_amount", too_large_response.data["error"])
        self.assertEqual(largest_response.status_code, 200)
        self.assertEqual(
            Fundraise.objects.get(created_by=author).goal_amount,
            Decimal("999999999.99"),
        )

    def test_hub_editor_can_update_another_users_grant_amount(self):
        # Arrange
        author = create_random_default_user("grant_owner", moderator=True)
        make_user_verified(author)
        editor, _hub = create_hub_editor("grant_editor", "Grant Editor Hub")
        make_user_verified(editor)

        self.client.force_authenticate(author)
        create_response = self.client.post(
            "/api/researchhubpost/",
            {
                "document_type": "GRANT",
                "created_by": author.id,
                "full_src": "body",
                "is_public": True,
                "renderable_text": self._long_body(),
                "title": self._long_title(),
                "grant_amount": 50000,
                "grant_currency": "USD",
                "grant_organization": "Original Foundation",
                "grant_description": "Original grant description",
            },
        )
        self.assertEqual(create_response.status_code, 200)
        grant = Grant.objects.get(id=create_response.data["grant"]["id"])
        pool_holding_before = grant.funding_pool.amount_holding
        cache.set("grant_available_funding", {"stale": True})

        # Act
        self.client.force_authenticate(editor)
        with patch(
            "researchhub_document.views.researchhub_post_views."
            "GrantCacheMixin.invalidate_grant_feed_cache"
        ) as invalidate_feed:
            update_response = self.client.post(
                "/api/researchhubpost/",
                {
                    "post_id": create_response.data["id"],
                    "document_type": "GRANT",
                    "created_by": author.id,
                    "full_src": "updated body",
                    "is_public": True,
                    "renderable_text": self._long_body(),
                    "title": self._long_title(),
                    "grant_amount": 75000,
                    "grant_currency": "USD",
                    "grant_organization": "Updated Foundation",
                    "grant_description": "Updated grant description",
                },
            )

        # Assert
        self.assertEqual(update_response.status_code, 200)
        self.assertEqual(update_response.data["grant"]["amount"]["usd"], 75000.0)
        grant.refresh_from_db()
        self.assertEqual(grant.amount, Decimal("75000.00"))
        self.assertEqual(grant.funding_pool.amount_holding, pool_holding_before)
        self.assertIsNone(cache.get("grant_available_funding"))
        invalidate_feed.assert_called_once()


class PreregistrationGrantAutoAttachTests(APITestCase):
    def setUp(self):
        self.user = create_random_default_user("prereg_user")
        make_user_verified(self.user)

        self.moderator = create_random_default_user("grant_mod")
        make_user_verified(self.moderator)
        grant_post = create_post(created_by=self.moderator, document_type=GRANT)
        self.grant = Grant.objects.create(
            created_by=self.moderator,
            unified_document=grant_post.unified_document,
            amount=Decimal("10000.00"),
            currency="USD",
            organization="Test Foundation",
            description="Test grant",
            status=Grant.OPEN,
        )

    def _create_post(self, document_type="PREREGISTRATION", extra_data=None):
        payload = {
            "document_type": document_type,
            "created_by": self.user.id,
            "full_src": "post body content",
            "is_public": True,
            "renderable_text": "x" * MIN_POST_BODY_LENGTH,
            "title": "x" * MIN_POST_TITLE_LENGTH,
        }
        if extra_data:
            payload.update(extra_data)
        return self.client.post("/api/researchhubpost/", payload)

    def test_create_preregistration_with_grant_id_auto_attaches(self):
        # Arrange
        self.client.force_authenticate(self.user)

        # Act
        response = self._create_post(extra_data={"grant_id": self.grant.id})

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            GrantApplication.objects.filter(
                grant=self.grant,
                preregistration_post_id=response.data["id"],
                applicant=self.user,
            ).exists()
        )
        # Default mechanism is FUNDING, so publish does not open a zero-goal fundraise.
        self.assertIsNone(response.data["fundraise"])
        self.assertEqual(self.grant.funding_mechanism, Grant.FUNDING)

    def test_create_auto_approved_preregistration_creates_journey(self) -> None:
        """Verify trusted preregistration creation creates a journey anchor."""
        # Arrange
        RiskScore.objects.update_or_create(
            user=self.user,
            defaults={"score": TRUSTED_THRESHOLD},
        )
        self.client.force_authenticate(self.user)

        # Act
        response = self._create_post(extra_data={"grant_id": self.grant.id})

        # Assert
        self.assertEqual(response.status_code, 200)
        journey = ResearchJourney.objects.get(
            preregistration_post_id=response.data["id"]
        )
        self.assertEqual(journey.grant_post, self.grant.unified_document.posts.first())

    def test_create_preregistration_without_grant_id_does_not_attach(self):
        # Arrange
        self.client.force_authenticate(self.user)

        # Act
        response = self._create_post()

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            GrantApplication.objects.filter(
                preregistration_post_id=response.data["id"],
            ).exists()
        )

    def test_create_preregistration_with_invalid_grant_id_returns_400(self):
        # Arrange
        self.client.force_authenticate(self.user)
        doc_count_before = ResearchhubUnifiedDocument.objects.count()

        # Act
        response = self._create_post(extra_data={"grant_id": 999999})

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertEqual(ResearchhubUnifiedDocument.objects.count(), doc_count_before)
        self.assertFalse(GrantApplication.objects.exists())

    def test_create_preregistration_with_closed_grant_returns_400(self):
        # Arrange
        self.grant.status = Grant.CLOSED
        self.grant.save()
        self.client.force_authenticate(self.user)
        doc_count_before = ResearchhubUnifiedDocument.objects.count()

        # Act
        response = self._create_post(extra_data={"grant_id": self.grant.id})

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertEqual(ResearchhubUnifiedDocument.objects.count(), doc_count_before)
        self.assertFalse(GrantApplication.objects.exists())

    def test_grant_id_ignored_for_non_preregistration_types(self):
        # Arrange
        self.client.force_authenticate(self.user)

        # Act
        response = self._create_post(
            document_type="DISCUSSION",
            extra_data={"grant_id": self.grant.id},
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertFalse(GrantApplication.objects.exists())

    def test_award_publish_allows_zero_goal(self):
        """An award proposal can open a fundraise with a goal of 0."""
        # Arrange
        self.grant.funding_mechanism = Grant.AWARD
        self.grant.save(update_fields=["funding_mechanism"])
        RscExchangeRate.objects.create(rate=0.5, real_rate=0.5, target_currency="USD")
        self.client.force_authenticate(self.user)

        # Act
        response = self._create_post(
            extra_data={
                "grant_id": self.grant.id,
                "fundraise_goal_amount": 0,
            }
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        fundraise = Fundraise.objects.get(
            unified_document__posts__id=response.data["id"]
        )
        self.assertEqual(fundraise.status, Fundraise.OPEN)
        self.assertEqual(fundraise.goal_amount, Decimal(0))
        self.assertAlmostEqual(
            fundraise.end_date.timestamp(),
            (datetime.now(UTC) + timedelta(days=30)).timestamp(),
            delta=60,
        )
        self.assertIsNotNone(fundraise.escrow)
        self.assertEqual(response.data["fundraise"]["id"], fundraise.id)
        self.assertTrue(
            GrantApplication.objects.filter(
                grant=self.grant,
                preregistration_post_id=response.data["id"],
            ).exists()
        )

    def test_award_publish_without_a_goal_opens_a_zero_goal_fundraise(self):
        """An award proposal with no goal still opens a fundraise at 0."""
        # Arrange
        self.grant.funding_mechanism = Grant.AWARD
        self.grant.save(update_fields=["funding_mechanism"])
        RscExchangeRate.objects.create(rate=0.5, real_rate=0.5, target_currency="USD")
        self.client.force_authenticate(self.user)

        # Act
        response = self._create_post(extra_data={"grant_id": self.grant.id})

        # Assert
        self.assertEqual(response.status_code, 200)
        fundraise = Fundraise.objects.get(
            unified_document__posts__id=response.data["id"]
        )
        self.assertEqual(fundraise.goal_amount, Decimal(0))
        self.assertEqual(fundraise.status, Fundraise.OPEN)

    def test_zero_goal_does_not_create_fundraise_for_funding_grant(self):
        """A client goal of 0 still counts as missing for a normal fundraise."""
        # Arrange
        self.client.force_authenticate(self.user)

        # Act
        response = self._create_post(
            extra_data={
                "grant_id": self.grant.id,
                "fundraise_goal_amount": 0,
            }
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data["fundraise"])
        self.assertFalse(
            Fundraise.objects.filter(
                unified_document__posts__id=response.data["id"]
            ).exists()
        )


class PreregistrationGrantsPayloadTests(APITestCase):
    """
    GET researchhubpost returns grants[] with proposal.ai_peer_review
    for preregistrations.
    """

    def setUp(self):
        self.user = create_random_default_user("prereg_grants_user")
        make_user_verified(self.user)
        self.moderator = create_random_default_user("prereg_grants_mod")
        make_user_verified(self.moderator)
        RscExchangeRate.objects.create(rate=0.5, real_rate=0.5, target_currency="USD")

        def make_grant(short_suffix):
            grant_post = create_post(created_by=self.moderator, document_type=GRANT)
            return Grant.objects.create(
                created_by=self.moderator,
                unified_document=grant_post.unified_document,
                amount=Decimal("10000.00"),
                currency="USD",
                organization=f"Org {short_suffix}",
                short_title=f"Grant {short_suffix}",
                description="Test grant",
                status=Grant.OPEN,
            )

        self.grant_a = make_grant("A")
        self.grant_b = make_grant("B")
        self.funding_pool_a = FundingPool.objects.create(
            grant=self.grant_a,
            created_by=self.moderator,
            amount_holding=100,
            amount_distributed=50,
            status=FundingPool.OPEN,
        )

        self.prereg_post = create_post(
            title="Prereg title for grants payload",
            renderable_text="x" * MIN_POST_BODY_LENGTH,
            created_by=self.user,
            document_type=PREREGISTRATION,
        )
        self.application_a = GrantApplication.objects.create(
            grant=self.grant_a,
            preregistration_post=self.prereg_post,
            applicant=self.user,
        )
        self.application_b = GrantApplication.objects.create(
            grant=self.grant_b,
            preregistration_post=self.prereg_post,
            applicant=self.user,
        )
        pending_prereg_post = create_post(
            title="Pending prereg title for grants payload",
            renderable_text="x" * MIN_POST_BODY_LENGTH,
            created_by=self.user,
            document_type=PREREGISTRATION,
        )
        pending_prereg_post.unified_document.status = ResearchhubUnifiedDocument.PENDING
        pending_prereg_post.unified_document.save(update_fields=["status"])
        GrantApplication.objects.create(
            grant=self.grant_a,
            preregistration_post=pending_prereg_post,
            applicant=self.user,
        )
        ProposalReview.objects.create(
            unified_document=self.prereg_post.unified_document,
            grant=self.grant_a,
            status=Status.COMPLETED,
            overall_rating=OverallRating.GOOD,
            overall_score_numeric=82,
        )

    def test_get_preregistration_includes_grants_and_ai_peer_review(self):
        self.grant_a.funding_mechanism = Grant.AWARD
        self.grant_a.save(update_fields=["funding_mechanism"])

        url = f"/api/researchhubpost/{self.prereg_post.id}/"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data["unified_document"]["is_public"],
            self.prereg_post.unified_document.is_public,
        )
        grants = response.data["grants"]
        self.assertEqual(len(grants), 2)
        by_grant_id = {g["id"]: g for g in grants}
        self.assertEqual(set(by_grant_id), {self.grant_a.id, self.grant_b.id})

        entry_a = by_grant_id[self.grant_a.id]
        self.assertEqual(entry_a["short_title"], "Grant A")
        self.assertEqual(entry_a["status"], Grant.OPEN)
        self.assertEqual(entry_a["organization"], "Org A")
        self.assertEqual(entry_a["currency"], "USD")
        grant_a_post = self.grant_a.unified_document.posts.first()
        self.assertEqual(entry_a["post_id"], grant_a_post.id)
        self.assertIsNone(entry_a["image_url"])
        self.assertEqual(entry_a["title"], grant_a_post.title)
        self.assertEqual(entry_a["applicant_count"], 1)
        self.assertEqual(
            entry_a["application_visibility"],
            Grant.APPLICATION_VISIBILITY_OPTIONAL,
        )
        self.assertEqual(entry_a["funding_mechanism"], Grant.AWARD)
        self.assertEqual(entry_a["application_id"], self.application_a.id)
        self.assertEqual(entry_a["created_by"]["id"], self.moderator.id)
        funding_pool_a = entry_a["funding_pool"]
        self.assertEqual(funding_pool_a["id"], self.funding_pool_a.id)
        self.assertEqual(funding_pool_a["status"], FundingPool.OPEN)
        self.assertEqual(float(funding_pool_a["amount_holding"]["rsc"]), 100.0)
        self.assertEqual(float(funding_pool_a["amount_distributed"]["rsc"]), 50.0)
        self.assertEqual(float(funding_pool_a["amount_raised"]["rsc"]), 150.0)
        self.assertIn("usd", funding_pool_a["amount_holding"])
        self.assertIn("usd", funding_pool_a["amount_distributed"])
        self.assertIn("usd", funding_pool_a["amount_raised"])
        proposal_a = entry_a["proposal"]
        self.assertEqual(
            proposal_a["unified_document_id"], self.prereg_post.unified_document_id
        )
        self.assertEqual(proposal_a["application_id"], self.application_a.id)
        review_a = proposal_a["ai_peer_review"]
        self.assertIsNotNone(review_a)
        review_obj = ProposalReview.objects.get(
            unified_document=self.prereg_post.unified_document,
            grant=self.grant_a,
        )
        expected_review = ProposalReviewSerializer(review_obj).data
        expected_json = json.loads(JSONRenderer().render(expected_review).decode())
        self.assertEqual(dict(review_a), expected_json)

        entry_b = by_grant_id[self.grant_b.id]
        grant_b_post = self.grant_b.unified_document.posts.first()
        self.assertEqual(entry_b["post_id"], grant_b_post.id)
        self.assertIsNone(entry_b["image_url"])
        self.assertEqual(entry_b["title"], grant_b_post.title)
        self.assertEqual(entry_b["applicant_count"], 1)
        self.assertEqual(entry_b["application_id"], self.application_b.id)
        self.assertEqual(entry_b["funding_mechanism"], Grant.FUNDING)
        self.assertEqual(entry_b["created_by"]["id"], self.moderator.id)
        self.assertIsNone(entry_b["funding_pool"])
        self.assertEqual(entry_b["proposal"]["application_id"], self.application_b.id)
        self.assertIsNone(entry_b["proposal"]["ai_peer_review"])

    def test_get_non_preregistration_returns_empty_grants(self):
        discussion = create_post(
            title="Discussion post",
            renderable_text="x" * MIN_POST_BODY_LENGTH,
            created_by=self.user,
            document_type="DISCUSSION",
        )
        response = self.client.get(f"/api/researchhubpost/{discussion.id}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["grants"], [])

    def test_returns_registered_report_id_for_completed_proposal(self) -> None:
        """Verify completed proposal work data includes its registered report ID."""
        # Arrange
        journey_service = JourneyService()
        journey = journey_service.get_or_create_for_preregistration(self.prereg_post)
        registered_report = create_post(
            created_by=self.moderator,
            document_type=REGISTERED_REPORT,
            title="Registered report for preregistration grants payload",
        )
        journey_service.attach_stage(journey, registered_report)

        # Act
        response = self.client.get(f"/api/researchhubpost/{self.prereg_post.id}/")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["registered_report_id"], registered_report.id)


class PostPeerReviewTests(TestCase):
    def test_peer_reviews_included_in_serialized_output(self):
        user1 = create_random_default_user("reviewer1")
        user2 = create_random_default_user("reviewer2")
        post = create_post(
            title="Post with reviews",
            created_by=user1,
        )
        post_ct = ContentType.objects.get_for_model(post)

        review1 = Review.objects.create(
            created_by=user1,
            unified_document=post.unified_document,
            content_type=post_ct,
            object_id=post.id,
            score=9,
        )
        review2 = Review.objects.create(
            created_by=user2,
            unified_document=post.unified_document,
            content_type=post_ct,
            object_id=post.id,
            score=7,
        )

        data = ResearchhubPostSerializer(post).data

        self.assertEqual(len(data["peer_reviews"]), 2)
        review_ids = {r["id"] for r in data["peer_reviews"]}
        self.assertEqual(review_ids, {review1.id, review2.id})

    def test_peer_reviews_excludes_removed(self):
        user1 = create_random_default_user("active_reviewer")
        user2 = create_random_default_user("removed_reviewer")
        post = create_post(
            title="Post with removed review",
            created_by=user1,
        )
        post_ct = ContentType.objects.get_for_model(post)

        active_review = Review.objects.create(
            created_by=user1,
            unified_document=post.unified_document,
            content_type=post_ct,
            object_id=post.id,
            score=8,
        )
        Review.objects.create(
            created_by=user2,
            unified_document=post.unified_document,
            content_type=post_ct,
            object_id=post.id,
            score=4,
            is_removed=True,
        )

        data = ResearchhubPostSerializer(post).data

        self.assertEqual(len(data["peer_reviews"]), 1)
        self.assertEqual(data["peer_reviews"][0]["id"], active_review.id)

    def test_peer_reviews_empty_when_none_exist(self):
        user = create_random_default_user("post_author")
        post = create_post(
            title="Post without reviews",
            created_by=user,
        )

        data = ResearchhubPostSerializer(post).data

        self.assertEqual(data["peer_reviews"], [])


class PostListRemovedPostsTests(APITestCase):
    def setUp(self):
        self.user = create_random_default_user("removed_posts_user")
        self.post = create_post(
            created_by=self.user, document_type=PREREGISTRATION, title="Kept"
        )
        self.removed_post = create_post(
            created_by=self.user, document_type=PREREGISTRATION, title="Removed"
        )
        self.removed_post.unified_document.is_removed = True
        self.removed_post.unified_document.save()

    def test_list_excludes_removed_posts(self):
        # Act
        response = self.client.get(
            f"/api/researchhubpost/?document_type={PREREGISTRATION}"
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        ids = [post["id"] for post in response.data["results"]]
        self.assertEqual(ids, [self.post.id])

    def test_removed_post_is_still_retrievable(self):
        # Act
        response = self.client.get(f"/api/researchhubpost/{self.removed_post.id}/")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id"], self.removed_post.id)
