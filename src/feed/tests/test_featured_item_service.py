import threading
from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock

from django.db import connection, connections, transaction
from django.utils import timezone

from feed.models import FeaturedItem
from feed.services.featured_item_service import FeaturedItemError, FeaturedItemService
from purchase.models import Fundraise, Grant
from purchase.related_models.constants.currency import USD
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
)
from user.tests.helpers import create_random_default_user
from utils.test_helpers import AWSMockTransactionTestCase


class FeaturedItemServiceTests(AWSMockTransactionTestCase):
    def setUp(self):
        super().setUp()
        self.grant_cache_invalidator = Mock()
        self.funding_cache_invalidator = Mock()
        self.service = FeaturedItemService(
            grant_cache_invalidator=self.grant_cache_invalidator,
            funding_cache_invalidator=self.funding_cache_invalidator,
        )
        self.moderator = create_random_default_user("featured-mod", moderator=True)

    def _create_rfp(self, status=Grant.OPEN, end_date=None, title="RFP"):
        post = create_post(created_by=self.moderator, document_type=GRANT, title=title)
        Grant.objects.create(
            created_by=self.moderator,
            unified_document=post.unified_document,
            amount=Decimal("1000.00"),
            currency=USD,
            organization="Org",
            description="desc",
            status=status,
            end_date=end_date,
        )
        return post.unified_document

    def _create_proposal(self, status=Fundraise.OPEN, title="Proposal"):
        post = create_post(
            created_by=self.moderator, document_type=PREREGISTRATION, title=title
        )
        Fundraise.objects.create(
            created_by=self.moderator,
            unified_document=post.unified_document,
            goal_amount=Decimal("5000.00"),
            goal_currency=USD,
            status=status,
        )
        return post.unified_document

    def _replace(self, item_type, documents):
        return self.service.replace(
            item_type, [document.id for document in documents], self.moderator
        )

    def test_replace_saves_items_in_order(self):
        # Arrange
        first = self._create_rfp(title="First")
        second = self._create_rfp(title="Second")

        # Act
        result = self._replace(FeaturedItem.RFP, [second, first])

        # Assert
        self.assertEqual(
            [item.unified_document_id for item in result], [second.id, first.id]
        )
        self.assertEqual([item.position for item in result], [1, 2])
        self.assertEqual(result[0].added_by, self.moderator)
        self.grant_cache_invalidator.assert_called_once()
        self.funding_cache_invalidator.assert_not_called()

    def test_replace_clears_cache_only_after_commit(self):
        # Arrange
        document = self._create_rfp()

        # Act
        with transaction.atomic():
            self._replace(FeaturedItem.RFP, [document])
            called_inside_transaction = self.grant_cache_invalidator.called

        # Assert
        self.assertFalse(called_inside_transaction)
        self.grant_cache_invalidator.assert_called_once()

    def test_rolled_back_replace_does_not_clear_cache(self):
        # Arrange
        document = self._create_rfp()

        # Act
        with self.assertRaises(RuntimeError), transaction.atomic():
            self._replace(FeaturedItem.RFP, [document])
            raise RuntimeError("roll back")

        # Assert
        self.assertFalse(FeaturedItem.objects.exists())
        self.grant_cache_invalidator.assert_not_called()

    def test_replace_proposals_clears_funding_cache(self):
        # Arrange
        document = self._create_proposal()

        # Act
        result = self._replace(FeaturedItem.PROPOSAL, [document])

        # Assert
        self.assertEqual([item.unified_document_id for item in result], [document.id])
        self.funding_cache_invalidator.assert_called_once()
        self.grant_cache_invalidator.assert_not_called()

    def test_replace_refuses_duplicates(self):
        # Arrange
        document = self._create_rfp()

        # Act / Assert
        with self.assertRaisesMessage(FeaturedItemError, "twice"):
            self._replace(FeaturedItem.RFP, [document, document])
        self.assertFalse(FeaturedItem.objects.exists())

    def test_replace_refuses_wrong_kind(self):
        # Arrange
        rfp = self._create_rfp()
        proposal = self._create_proposal()

        # Act / Assert
        with self.assertRaises(FeaturedItemError):
            self._replace(FeaturedItem.PROPOSAL, [rfp])
        with self.assertRaises(FeaturedItemError):
            self._replace(FeaturedItem.RFP, [proposal])
        self.assertFalse(FeaturedItem.objects.exists())

    def test_replace_refuses_closed_expired_or_removed_rfp(self):
        # Arrange
        closed = self._create_rfp(status=Grant.CLOSED, title="Closed")
        expired = self._create_rfp(
            end_date=timezone.now() - timedelta(days=1), title="Expired"
        )
        removed = self._create_rfp(title="Removed")
        removed.is_removed = True
        removed.save(update_fields=["is_removed"])

        # Act / Assert
        for document in (closed, expired, removed):
            with self.assertRaisesMessage(FeaturedItemError, "Only open RFPs"):
                self._replace(FeaturedItem.RFP, [document])
        self.grant_cache_invalidator.assert_not_called()

    def test_replace_refuses_closed_or_private_proposal(self):
        # Arrange
        closed = self._create_proposal(status=Fundraise.COMPLETED, title="Done")
        private = self._create_proposal(title="Private")
        private.is_public = False
        private.save(update_fields=["is_public"])

        # Act / Assert
        for document in (closed, private):
            with self.assertRaises(FeaturedItemError):
                self._replace(FeaturedItem.PROPOSAL, [document])

    def test_unknown_type_is_refused(self):
        # Arrange
        document = self._create_rfp()

        # Act / Assert
        with self.assertRaisesMessage(FeaturedItemError, "Unknown featured item"):
            self.service.replace("PAPER", [document.id], self.moderator)
        with self.assertRaisesMessage(FeaturedItemError, "Unknown featured item"):
            self.service.list_items("PAPER")

    def test_list_items_hides_items_that_closed(self):
        # Arrange
        open_document = self._create_rfp(title="Open")
        closing = self._create_rfp(title="Closing")
        self._replace(FeaturedItem.RFP, [open_document, closing])
        Grant.objects.filter(unified_document=closing).update(status=Grant.CLOSED)

        # Act
        result = list(self.service.list_items(FeaturedItem.RFP))

        # Assert
        self.assertEqual(
            [item.unified_document_id for item in result], [open_document.id]
        )

    def test_replace_with_empty_list_clears_it(self):
        # Arrange
        self._replace(FeaturedItem.RFP, [self._create_rfp()])
        self.grant_cache_invalidator.reset_mock()

        # Act
        result = self.service.replace(FeaturedItem.RFP, [], self.moderator)

        # Assert
        self.assertEqual(result, [])
        self.assertFalse(FeaturedItem.objects.exists())
        self.grant_cache_invalidator.assert_called_once()

    def test_removed_document_is_hidden_and_hard_delete_cascades(self):
        # Arrange
        document = self._create_rfp()
        self._replace(FeaturedItem.RFP, [document])

        # Act
        document.delete()  # soft delete: sets is_removed
        hidden_after_soft_delete = not self.service.list_items(
            FeaturedItem.RFP
        ).exists()
        document.delete(soft=False)

        # Assert
        self.assertTrue(hidden_after_soft_delete)
        self.assertFalse(FeaturedItem.objects.exists())

    def test_replace_applies_the_whole_list_with_one_cache_clear(self):
        # Arrange
        kept = self._create_rfp(title="Kept")
        dropped = self._create_rfp(title="Dropped")
        new = self._create_rfp(title="New")
        self._replace(FeaturedItem.RFP, [kept, dropped])
        self.grant_cache_invalidator.reset_mock()

        # Act
        result = self.service.replace(
            FeaturedItem.RFP, [new.id, kept.id], self.moderator
        )

        # Assert
        self.assertEqual(
            [item.unified_document_id for item in result], [new.id, kept.id]
        )
        self.assertEqual([item.position for item in result], [1, 2])
        self.assertEqual(result[0].added_by, self.moderator)
        self.assertFalse(FeaturedItem.objects.filter(unified_document=dropped).exists())
        self.grant_cache_invalidator.assert_called_once()

    def test_replace_with_same_list_does_not_clear_cache(self):
        # Arrange
        first = self._create_rfp(title="First")
        second = self._create_rfp(title="Second")
        self.service.replace(FeaturedItem.RFP, [first.id, second.id], self.moderator)
        self.grant_cache_invalidator.reset_mock()

        # Act
        self.service.replace(FeaturedItem.RFP, [first.id, second.id], self.moderator)

        # Assert
        self.grant_cache_invalidator.assert_not_called()

    def test_replace_refuses_closed_items_and_changes_nothing(self):
        # Arrange
        open_doc = self._create_rfp(title="Open")
        closed_doc = self._create_rfp(status=Grant.CLOSED, title="Closed")
        self._replace(FeaturedItem.RFP, [open_doc])

        # Act / Assert
        with self.assertRaisesMessage(FeaturedItemError, "Only open RFPs"):
            self._replace(FeaturedItem.RFP, [open_doc, closed_doc])
        self.assertEqual(
            list(FeaturedItem.objects.values_list("unified_document_id", flat=True)),
            [open_doc.id],
        )

    def test_replace_keeps_items_that_closed_after_the_open_ones(self):
        # Arrange
        closing = self._create_rfp(title="Closing")
        other = self._create_rfp(title="Other")
        self._replace(FeaturedItem.RFP, [closing])
        closing_item = FeaturedItem.objects.get(unified_document=closing)
        Grant.objects.filter(unified_document=closing).update(status=Grant.CLOSED)

        # Act
        self.service.replace(FeaturedItem.RFP, [other.id], self.moderator)

        # Assert
        positions = dict(
            FeaturedItem.objects.values_list("unified_document_id", "position")
        )
        self.assertEqual(positions, {other.id: 1, closing.id: 2})
        self.assertTrue(FeaturedItem.objects.filter(pk=closing_item.pk).exists())

    def test_saves_of_one_type_hold_a_lock_other_saves_wait_for(self):
        # Arrange
        results = {}

        def try_lock(item_type):
            # Another request: its own thread, so its own database connection.
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_try_advisory_lock(hashtext(%s))",
                    [f"feed.featured_item:{item_type}"],
                )
                got = cursor.fetchone()[0]
                if got:
                    cursor.execute(
                        "SELECT pg_advisory_unlock(hashtext(%s))",
                        [f"feed.featured_item:{item_type}"],
                    )
            results[item_type] = got
            connections.close_all()

        # Act
        with transaction.atomic():
            FeaturedItemService._lock_item_type(FeaturedItem.RFP)
            for item_type in (FeaturedItem.RFP, FeaturedItem.PROPOSAL):
                thread = threading.Thread(target=try_lock, args=(item_type,))
                thread.start()
                thread.join()

        # Assert
        self.assertEqual(
            results, {FeaturedItem.RFP: False, FeaturedItem.PROPOSAL: True}
        )
