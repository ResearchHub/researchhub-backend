from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock

from django.db import transaction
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

    def _ids(self, item_type):
        return list(self.service.list_items(item_type).values_list("id", flat=True))

    def test_add_places_items_at_the_end(self):
        # Arrange
        first_doc = self._create_rfp(title="First")
        second_doc = self._create_rfp(title="Second")

        # Act
        first = self.service.add(FeaturedItem.RFP, first_doc.id, self.moderator)
        second = self.service.add(FeaturedItem.RFP, second_doc.id, self.moderator)

        # Assert
        self.assertEqual((first.position, second.position), (1, 2))
        self.assertEqual(second.added_by, self.moderator)
        self.assertEqual(self._ids(FeaturedItem.RFP), [first.id, second.id])
        self.assertEqual(self.grant_cache_invalidator.call_count, 2)
        self.funding_cache_invalidator.assert_not_called()

    def test_add_clears_cache_only_after_commit(self):
        # Arrange
        doc = self._create_rfp()

        # Act
        with transaction.atomic():
            self.service.add(FeaturedItem.RFP, doc.id, self.moderator)
            called_inside_transaction = self.grant_cache_invalidator.called

        # Assert
        self.assertFalse(called_inside_transaction)
        self.grant_cache_invalidator.assert_called_once()

    def test_rolled_back_add_does_not_clear_cache(self):
        # Arrange
        doc = self._create_rfp()

        # Act
        with self.assertRaises(RuntimeError), transaction.atomic():
            self.service.add(FeaturedItem.RFP, doc.id, self.moderator)
            raise RuntimeError("roll back")

        # Assert
        self.assertFalse(FeaturedItem.objects.exists())
        self.grant_cache_invalidator.assert_not_called()

    def test_add_proposal_clears_funding_cache(self):
        # Arrange
        doc = self._create_proposal()

        # Act
        item = self.service.add(FeaturedItem.PROPOSAL, doc.id, self.moderator)

        # Assert
        self.assertEqual(self._ids(FeaturedItem.PROPOSAL), [item.id])
        self.funding_cache_invalidator.assert_called_once()
        self.grant_cache_invalidator.assert_not_called()

    def test_add_refuses_duplicate(self):
        # Arrange
        doc = self._create_rfp()
        self.service.add(FeaturedItem.RFP, doc.id, self.moderator)

        # Act / Assert
        with self.assertRaisesMessage(FeaturedItemError, "already featured"):
            self.service.add(FeaturedItem.RFP, doc.id, self.moderator)
        self.assertEqual(FeaturedItem.objects.count(), 1)

    def test_add_refuses_wrong_kind(self):
        # Arrange
        rfp_doc = self._create_rfp()
        proposal_doc = self._create_proposal()

        # Act / Assert
        with self.assertRaises(FeaturedItemError):
            self.service.add(FeaturedItem.PROPOSAL, rfp_doc.id, self.moderator)
        with self.assertRaises(FeaturedItemError):
            self.service.add(FeaturedItem.RFP, proposal_doc.id, self.moderator)
        self.assertFalse(FeaturedItem.objects.exists())

    def test_add_refuses_closed_expired_or_removed_rfp(self):
        # Arrange
        closed = self._create_rfp(status=Grant.CLOSED, title="Closed")
        expired = self._create_rfp(
            end_date=timezone.now() - timedelta(days=1), title="Expired"
        )
        removed = self._create_rfp(title="Removed")
        removed.is_removed = True
        removed.save(update_fields=["is_removed"])

        # Act / Assert
        for doc in (closed, expired, removed):
            with self.assertRaisesMessage(FeaturedItemError, "Only open RFPs"):
                self.service.add(FeaturedItem.RFP, doc.id, self.moderator)
        self.grant_cache_invalidator.assert_not_called()

    def test_add_refuses_closed_or_private_proposal(self):
        # Arrange
        closed = self._create_proposal(status=Fundraise.COMPLETED, title="Done")
        private = self._create_proposal(title="Private")
        private.is_public = False
        private.save(update_fields=["is_public"])

        # Act / Assert
        for doc in (closed, private):
            with self.assertRaises(FeaturedItemError):
                self.service.add(FeaturedItem.PROPOSAL, doc.id, self.moderator)

    def test_add_refuses_unknown_type(self):
        # Arrange
        doc = self._create_rfp()

        # Act / Assert
        with self.assertRaisesMessage(FeaturedItemError, "Unknown featured item"):
            self.service.add("PAPER", doc.id, self.moderator)

    def test_list_items_hides_items_that_closed(self):
        # Arrange
        open_doc = self._create_rfp(title="Open")
        closing_doc = self._create_rfp(title="Closing")
        open_item = self.service.add(FeaturedItem.RFP, open_doc.id, self.moderator)
        self.service.add(FeaturedItem.RFP, closing_doc.id, self.moderator)
        Grant.objects.filter(unified_document=closing_doc).update(status=Grant.CLOSED)

        # Act
        ids = self._ids(FeaturedItem.RFP)

        # Assert
        self.assertEqual(ids, [open_item.id])

    def test_remove_deletes_row_and_clears_cache(self):
        # Arrange
        doc = self._create_rfp()
        item = self.service.add(FeaturedItem.RFP, doc.id, self.moderator)
        self.grant_cache_invalidator.reset_mock()

        # Act
        self.service.remove(item.id)

        # Assert
        self.assertFalse(FeaturedItem.objects.exists())
        self.grant_cache_invalidator.assert_called_once()

    def test_remove_missing_item_raises(self):
        # Act / Assert
        with self.assertRaises(FeaturedItem.DoesNotExist):
            self.service.remove(999999)

    def test_reorder_sets_new_order(self):
        # Arrange
        items = [
            self.service.add(
                FeaturedItem.RFP, self._create_rfp(title=f"R{i}").id, self.moderator
            )
            for i in range(3)
        ]
        self.grant_cache_invalidator.reset_mock()
        new_order = [items[2].id, items[0].id, items[1].id]

        # Act
        result = self.service.reorder(FeaturedItem.RFP, new_order)

        # Assert
        self.assertEqual([item.id for item in result], new_order)
        self.assertEqual([item.position for item in result], [1, 2, 3])
        self.grant_cache_invalidator.assert_called_once()

    def test_reorder_with_same_order_does_not_clear_cache(self):
        # Arrange
        items = [
            self.service.add(
                FeaturedItem.RFP, self._create_rfp(title=f"R{i}").id, self.moderator
            )
            for i in range(2)
        ]
        self.grant_cache_invalidator.reset_mock()

        # Act
        self.service.reorder(FeaturedItem.RFP, [item.id for item in items])

        # Assert
        self.grant_cache_invalidator.assert_not_called()

    def test_reorder_refuses_ids_that_do_not_match(self):
        # Arrange
        first = self.service.add(
            FeaturedItem.RFP, self._create_rfp(title="A").id, self.moderator
        )
        second = self.service.add(
            FeaturedItem.RFP, self._create_rfp(title="B").id, self.moderator
        )
        proposal = self.service.add(
            FeaturedItem.PROPOSAL, self._create_proposal().id, self.moderator
        )

        # Act / Assert
        for ids in (
            [first.id],
            [first.id, second.id, proposal.id],
            [first.id, first.id],
            [first.id, second.id, 999999],
        ):
            with self.assertRaisesMessage(FeaturedItemError, "list changed"):
                self.service.reorder(FeaturedItem.RFP, ids)
        self.assertEqual(self._ids(FeaturedItem.RFP), [first.id, second.id])

    def test_reorder_keeps_closed_items_after_open_ones(self):
        # Arrange
        closed = self.service.add(
            FeaturedItem.RFP, self._create_rfp(title="A").id, self.moderator
        )
        b = self.service.add(
            FeaturedItem.RFP, self._create_rfp(title="B").id, self.moderator
        )
        c = self.service.add(
            FeaturedItem.RFP, self._create_rfp(title="C").id, self.moderator
        )
        Grant.objects.filter(unified_document=closed.unified_document).update(
            status=Grant.CLOSED
        )

        # Act
        self.service.reorder(FeaturedItem.RFP, [c.id, b.id])

        # Assert
        positions = dict(FeaturedItem.objects.values_list("id", "position"))
        self.assertEqual(positions, {c.id: 1, b.id: 2, closed.id: 3})

    def test_removed_document_is_hidden_and_hard_delete_cascades(self):
        # Arrange
        doc = self._create_rfp()
        self.service.add(FeaturedItem.RFP, doc.id, self.moderator)

        # Act
        doc.delete()  # soft delete: sets is_removed
        hidden_after_soft_delete = self._ids(FeaturedItem.RFP) == []
        doc.delete(soft=False)

        # Assert
        self.assertTrue(hidden_after_soft_delete)
        self.assertFalse(FeaturedItem.objects.exists())
