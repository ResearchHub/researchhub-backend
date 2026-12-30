from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock

from django.core.files.base import ContentFile
from django.test import SimpleTestCase, TestCase

from purchase.models import Grant
from researchhub_document.helpers import create_post
from researchhub_document.models import ResearchhubUnifiedDocument
from researchhub_document.related_models.constants.document_type import GRANT
from user.tests.helpers import create_random_authenticated_user


class GrantModelTests(TestCase):
    def setUp(self):
        # Create a moderator user
        self.user = create_random_authenticated_user("grant_model", moderator=True)

        # Create a grant post
        self.post = create_post(created_by=self.user, document_type=GRANT)

        # Create a grant
        self.grant = Grant.objects.create(
            created_by=self.user,
            unified_document=self.post.unified_document,
            amount=Decimal("50000.00"),
            currency="USD",
            organization="National Science Foundation",
            description="Research grant for innovative AI applications in healthcare",
            status=Grant.OPEN,
        )

    def test_grant_creation(self):
        """Test that a grant can be created successfully"""
        grant = Grant.objects.create(
            created_by=self.user,
            unified_document=self.post.unified_document,
            amount=Decimal("25000.00"),
            currency="USD",
            organization="Test Foundation",
            description="Test grant description",
        )

        self.assertIsNotNone(grant.id)
        self.assertEqual(grant.created_by, self.user)
        self.assertEqual(grant.unified_document, self.post.unified_document)
        self.assertEqual(grant.amount, Decimal("25000.00"))
        self.assertEqual(grant.currency, "USD")
        self.assertEqual(grant.organization, "Test Foundation")
        self.assertEqual(grant.description, "Test grant description")
        self.assertEqual(grant.status, Grant.PENDING)  # Default status

    def test_grant_str_representation(self):
        """Test the string representation of a grant"""
        expected = "National Science Foundation - 50000.00 USD"
        self.assertEqual(str(self.grant), expected)

    def test_is_expired_no_end_date(self):
        """Test that a grant with no end date is not expired"""
        self.assertIsNone(self.grant.end_date)
        self.assertFalse(self.grant.is_expired())

    def test_is_expired_future_end_date(self):
        """Test that a grant with a future end date is not expired"""
        future_date = datetime.now(UTC) + timedelta(days=30)
        self.grant.end_date = future_date
        self.grant.save()

        self.assertFalse(self.grant.is_expired())

    def test_is_expired_past_end_date(self):
        """Test that a grant with a past end date is expired"""
        past_date = datetime.now(UTC) - timedelta(days=1)
        self.grant.end_date = past_date
        self.grant.save()

        self.assertTrue(self.grant.is_expired())

    def test_is_active_open_not_expired(self):
        """Test that an open grant that's not expired is active"""
        future_date = datetime.now(UTC) + timedelta(days=30)
        self.grant.end_date = future_date
        self.grant.status = Grant.OPEN
        self.grant.save()

        self.assertTrue(self.grant.is_active())

    def test_is_active_open_expired(self):
        """Test that an open grant that's expired is not active"""
        past_date = datetime.now(UTC) - timedelta(days=1)
        self.grant.end_date = past_date
        self.grant.status = Grant.OPEN
        self.grant.save()

        self.assertFalse(self.grant.is_active())

    def test_is_active_closed(self):
        """Test that a closed grant is not active"""
        self.grant.status = Grant.CLOSED
        self.grant.save()

        self.assertFalse(self.grant.is_active())

    def test_is_active_completed(self):
        """Test that a completed grant is not active"""
        self.grant.status = Grant.COMPLETED
        self.grant.save()

        self.assertFalse(self.grant.is_active())

    def test_is_active_no_end_date(self):
        """Test that an open grant with no end date is active"""
        self.grant.status = Grant.OPEN
        self.grant.end_date = None
        self.grant.save()

        self.assertTrue(self.grant.is_active())

    def test_grant_status_choices(self):
        """Test that all status choices are valid"""
        # Test OPEN status
        self.grant.status = Grant.OPEN
        self.grant.save()
        self.assertEqual(self.grant.status, Grant.OPEN)

        # Test CLOSED status
        self.grant.status = Grant.CLOSED
        self.grant.save()
        self.assertEqual(self.grant.status, Grant.CLOSED)

        # Test COMPLETED status
        self.grant.status = Grant.COMPLETED
        self.grant.save()
        self.assertEqual(self.grant.status, Grant.COMPLETED)

    def test_grant_amount_precision(self):
        """Test that grant amounts maintain proper decimal precision"""
        grant = Grant.objects.create(
            created_by=self.user,
            unified_document=self.post.unified_document,
            amount=Decimal("12345.67"),
            currency="USD",
            organization="Test Foundation",
            description="Test precision",
        )

        self.assertEqual(grant.amount, Decimal("12345.67"))

    def test_grant_relationships(self):
        """Test that grant relationships work correctly"""
        # Test foreign key to user
        self.assertEqual(self.grant.created_by, self.user)
        self.assertIn(self.grant, self.user.grants.all())

        # Test foreign key to unified document
        self.assertEqual(self.grant.unified_document, self.post.unified_document)
        self.assertIn(self.grant, self.post.unified_document.grants.all())

    def test_grant_with_end_date(self):
        """Test creating a grant with an end date"""
        end_date = datetime.now(UTC) + timedelta(days=60)
        grant = Grant.objects.create(
            created_by=self.user,
            unified_document=self.post.unified_document,
            amount=Decimal("15000.00"),
            currency="USD",
            organization="Test Foundation",
            description="Test grant with deadline",
            status=Grant.OPEN,
            end_date=end_date,
        )

        self.assertEqual(grant.end_date, end_date)
        self.assertFalse(grant.is_expired())
        self.assertTrue(grant.is_active())

    def test_multiple_grants_per_user(self):
        """Test that a user can create multiple grants"""
        grant2 = Grant.objects.create(
            created_by=self.user,
            unified_document=self.post.unified_document,
            amount=Decimal("75000.00"),
            currency="USD",
            organization="Another Foundation",
            description="Second grant",
        )

        user_grants = self.user.grants.all()
        self.assertEqual(user_grants.count(), 2)
        self.assertIn(self.grant, user_grants)
        self.assertIn(grant2, user_grants)

    def test_get_llm_context_text_combines_terms_and_post_body(self):
        """LLM context text combines structured terms with the post body."""
        # Act
        text = self.grant.get_llm_context_text()

        # Assert
        self.assertIn("Organization: National Science Foundation", text)
        self.assertIn(
            "Research grant for innovative AI applications in healthcare", text
        )

    def test_get_llm_context_text_omits_blank_fields(self):
        """Blank short_title / organization are skipped, not rendered empty."""
        # Arrange
        self.grant.short_title = None
        self.grant.organization = None
        self.grant.save()

        # Act
        text = self.grant.get_llm_context_text()

        # Assert
        self.assertNotIn("Title:", text)
        self.assertNotIn("Organization:", text)
        self.assertIn(
            "Research grant for innovative AI applications in healthcare", text
        )

    def test_get_llm_context_text_includes_post_body(self):
        # Arrange
        self.post.discussion_src.save("rfp.md", ContentFile(b"# Call"))

        # Act
        text = self.grant.get_llm_context_text()

        # Assert
        self.assertTrue(text.endswith("# Call"))

    def test_get_body_reads_the_post_markdown(self):
        # Arrange
        self.post.discussion_src.save("rfp.md", ContentFile(b"# Call"))

        # Act
        body = self.grant.get_body()

        # Assert
        self.assertEqual(body, "# Call")

    def test_get_body_falls_back_to_plain_text(self):
        """Posts without a stored body fall back to their plain text."""
        # Act
        body = self.grant.get_body()

        # Assert
        self.assertEqual(body, "some text")

    def test_get_body_without_post(self):
        # Arrange
        document = ResearchhubUnifiedDocument.objects.create(document_type=GRANT)
        grant = Grant.objects.create(
            created_by=self.user,
            unified_document=document,
            amount=Decimal("1000.00"),
            currency="USD",
            organization="Test Foundation",
            description="Test grant description",
            status=Grant.OPEN,
        )

        # Act
        body = grant.get_body()

        # Assert
        self.assertIsNone(body)

    def test_grant_meta_indexes(self):
        """Test that the model's indexes are properly configured"""
        # This test ensures that our model's Meta.indexes are defined
        # The actual index creation is tested at the database level
        meta = Grant._meta
        indexes = meta.indexes

        # Check that we have the expected number of indexes
        self.assertEqual(len(indexes), 3)

        # Check that the indexes cover the fields we expect
        index_fields = [list(index.fields) for index in indexes]
        expected_fields = [["status"], ["organization"], ["end_date"]]

        for expected in expected_fields:
            self.assertIn(expected, index_fields)


class GrantPendingModelTests(TestCase):
    def setUp(self):
        self.user = create_random_authenticated_user("pending_model")
        self.post = create_post(created_by=self.user, document_type=GRANT)
        self.grant = Grant.objects.create(
            created_by=self.user,
            unified_document=self.post.unified_document,
            amount=Decimal("25000.00"),
            description="Test pending grant",
        )

    def test_default_status_is_pending(self):
        self.assertEqual(self.grant.status, Grant.PENDING)

    def test_pending_grant_is_not_active(self):
        self.assertFalse(self.grant.is_active())

    def test_declined_grant_is_not_active(self):
        # Arrange
        self.grant.status = Grant.DECLINED
        self.grant.save()

        # Assert
        self.assertFalse(self.grant.is_active())

    def test_pending_and_declined_are_valid_status_choices(self):
        for val in (Grant.PENDING, Grant.DECLINED):
            self.grant.status = val
            self.grant.full_clean()


class GrantLLMContextTextTests(SimpleTestCase):
    """Unit-test get_llm_context_text logic without a database."""

    def test_combines_metadata_and_post_body(self):
        # Arrange
        grant = MagicMock()
        grant.short_title = "My RFP"
        grant.organization = "NIH"
        grant.description = "Do good science."
        grant.get_body.return_value = "# Details\nMore"

        # Act
        text = Grant.get_llm_context_text(grant)

        # Assert
        self.assertIn("My RFP", text)
        self.assertIn("NIH", text)
        self.assertIn("Do good science.", text)
        self.assertIn("# Details", text)

    def test_handles_missing_body(self):
        # Arrange
        grant = MagicMock()
        grant.short_title = None
        grant.organization = None
        grant.description = "Solo body"
        grant.get_body.return_value = None

        # Act / Assert
        self.assertEqual(Grant.get_llm_context_text(grant).strip(), "Solo body")
