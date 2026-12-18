import json
import uuid
from decimal import Decimal
from unittest.mock import patch

from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory

from note.models import Note, NoteContent
from purchase.models import Fundraise, Grant
from purchase.related_models.fundraise_model import (
    FundraiseContributorsSummary,
    FundraiseContributorSummary,
)
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from purchase.services.fundraise_service import FundraiseService
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import (
    DISCUSSION,
    GRANT,
    PREREGISTRATION,
)
from researchhub_document.serializers import (
    DynamicPostSerializer,
    ResearchhubUnifiedDocumentSerializer,
)
from user.models import Organization, User
from user.tests.helpers import make_user_verified
from utils.test_helpers import AWSMockTestCase

DRAFT_SECRET = "UNPUBLISHED-DRAFT-SECRET"


def _make_user(name: str, moderator: bool = False) -> User:
    user = User.objects.create_user(
        username=f"{name}-{uuid.uuid4().hex[:8]}",
        password=uuid.uuid4().hex,
    )
    if moderator:
        user.moderator = True
        user.save(update_fields=["moderator"])
    make_user_verified(user)
    return user


class PostNotePrivacyTests(AWSMockTestCase):
    """A published post never carries its private note or the note's draft."""

    def setUp(self):
        super().setUp()
        self.author = _make_user("author")
        self.outsider = _make_user("outsider")
        organization = Organization.objects.create(
            name=f"org-{uuid.uuid4().hex[:8]}",
            slug=f"org-{uuid.uuid4().hex[:8]}",
        )
        self.post = create_post(
            title="Published title",
            created_by=self.author,
            document_type=DISCUSSION,
        )
        self.note = Note.objects.create(
            created_by=self.author,
            organization=organization,
            title="Draft title",
            unified_document=self.post.unified_document,
        )
        # The author keeps editing the note after publishing.
        self.note.latest_version = NoteContent.objects.create(
            note=self.note,
            plain_text=DRAFT_SECRET,
            json={"type": "doc", "content": [{"type": "text", "text": DRAFT_SECRET}]},
        )
        self.note.save(update_fields=["latest_version"])
        self.post.note = self.note
        self.post.save(update_fields=["note"])

    def _get(self, url: str, user: User | None = None):
        client = APIClient()
        if user is not None:
            client.force_authenticate(user)
        return client.get(url)

    def _assert_no_note(self, data) -> None:
        payload = json.dumps(data, default=str)
        self.assertNotIn(DRAFT_SECRET, payload)
        self.assertNotIn('"note":', payload)

    def test_post_detail_hides_note_from_anonymous_viewer(self):
        # Act
        response = self._get(f"/api/researchhubpost/{self.post.id}/")

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self._assert_no_note(response.data)
        self.assertIsNone(response.data["note_id"])

    def test_post_detail_hides_note_id_from_outsider(self):
        # Act
        response = self._get(f"/api/researchhubpost/{self.post.id}/", self.outsider)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self._assert_no_note(response.data)
        self.assertIsNone(response.data["note_id"])

    def test_post_detail_gives_author_only_the_note_id(self):
        # Act
        response = self._get(f"/api/researchhubpost/{self.post.id}/", self.author)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self._assert_no_note(response.data)
        self.assertEqual(response.data["note_id"], self.note.id)

    def test_post_list_hides_note(self):
        # Act
        response = self._get(f"/api/researchhubpost/?post_id={self.post.id}")

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self._assert_no_note(response.data)

    def test_unified_document_documents_hide_note(self):
        # Arrange
        request = APIRequestFactory().get("/")
        request.user = self.outsider

        # Act
        data = ResearchhubUnifiedDocumentSerializer(
            self.post.unified_document, context={"request": request}
        ).data

        # Assert
        self._assert_no_note(data)

    def test_dynamic_post_serializer_has_no_note_field(self):
        # Arrange
        request = APIRequestFactory().get("/")
        request.user = self.author
        context = {
            "request": request,
            # A post embeds its unified document, which embeds its posts again.
            # Callers bound that cycle through the context; with no entry here
            # it runs until the interpreter is out of stack.
            "doc_duds_get_documents": {"_exclude_fields": ["unified_document"]},
        }

        # Act
        data = DynamicPostSerializer(self.post, context=context).data

        # Assert
        embedded_posts = data["unified_document"]["documents"]
        self.assertEqual([post["id"] for post in embedded_posts], [self.post.id])
        self.assertIn("renderable_text", embedded_posts[0])
        self.assertNotIn("note", data)
        self.assertNotIn("note", embedded_posts[0])
        self._assert_no_note(data)


class PostFundingPeoplePrivacyTests(AWSMockTestCase):
    """People on a post's grant or fundraise are a name and a profile only."""

    PUBLIC_PERSON_FIELDS = {"id", "author_profile", "first_name", "last_name"}

    def setUp(self):
        super().setUp()
        self.author = _make_user("author")
        self.person = _make_user("person")
        self.person.email = "private-person@example.com"
        self.person.save(update_fields=["email"])
        RscExchangeRate.objects.create(rate=1.0)

    def _get_as_guest(self, post):
        return APIClient().get(f"/api/researchhubpost/{post.id}/")

    def test_grant_contacts_expose_only_public_fields_to_guests(self):
        # Arrange
        post = create_post(created_by=self.author, document_type=GRANT)
        grant = Grant.objects.create(
            created_by=self.author,
            unified_document=post.unified_document,
            amount=Decimal("1000.00"),
            currency="USD",
            organization="Test Org",
            description="Test grant",
            status=Grant.OPEN,
        )
        grant.contacts.add(self.person)

        # Act
        response = self._get_as_guest(post)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        contacts = response.data["grant"]["contacts"]
        self.assertEqual(len(contacts), 1)
        self.assertEqual(contacts[0]["id"], self.person.id)
        self.assertEqual(set(contacts[0]), self.PUBLIC_PERSON_FIELDS)
        self.assertNotIn(self.person.email, json.dumps(response.data, default=str))

    def test_fundraise_contributors_expose_only_public_fields_to_guests(self):
        # Arrange
        post = create_post(created_by=self.author, document_type=PREREGISTRATION)
        FundraiseService().create_fundraise_with_escrow(
            user=self.author,
            unified_document=post.unified_document,
            goal_amount=Decimal("1000.00"),
            goal_currency="USD",
        )
        summary = FundraiseContributorsSummary(
            total=1,
            top=[
                FundraiseContributorSummary(
                    user=self.person,
                    total_rsc=10.0,
                    total_rsc_usd_snapshot=10.0,
                    total_usd=0.0,
                    contributions=[],
                )
            ],
        )

        # Act
        with patch.object(Fundraise, "get_contributors_summary", return_value=summary):
            response = self._get_as_guest(post)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        contributors = response.data["fundraise"]["contributors"]["top"]
        self.assertEqual(len(contributors), 1)
        self.assertEqual(
            set(contributors[0]),
            self.PUBLIC_PERSON_FIELDS | {"total_contribution", "contributions"},
        )
        self.assertNotIn(self.person.email, json.dumps(response.data, default=str))
