from collections.abc import Callable

from django.db import IntegrityError, transaction
from django.db.models import Exists, Max, OuterRef, Q, QuerySet
from django.utils import timezone

from feed.models import FeaturedItem
from feed.views.funding_cache_mixin import FundingCacheMixin
from feed.views.grant_cache_mixin import GrantCacheMixin
from purchase.models import Fundraise, Grant
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
)
from researchhub_document.related_models.researchhub_unified_document_model import (
    ResearchhubUnifiedDocument,
)
from user.models import User


class FeaturedItemError(ValueError):
    """A featured item change that breaks a rule. The API returns it as a 400."""


class FeaturedItemService:
    """Keep the moderator-curated Featured order for RFPs and proposals."""

    def __init__(
        self,
        grant_cache_invalidator: Callable[[], None] | None = None,
        funding_cache_invalidator: Callable[[], None] | None = None,
    ) -> None:
        self.grant_cache_invalidator = (
            grant_cache_invalidator or GrantCacheMixin.invalidate_grant_feed_cache
        )
        self.funding_cache_invalidator = (
            funding_cache_invalidator or FundingCacheMixin.invalidate_funding_feed_cache
        )

    def list_items(self, item_type: str) -> QuerySet[FeaturedItem]:
        """Featured items of one type that are still open, in position order."""
        self._check_item_type(item_type)
        return (
            FeaturedItem.objects.filter(item_type=item_type)
            .filter(self._open_document_q(item_type, "unified_document"))
            .select_related("unified_document")
            .order_by("position", "id")
        )

    def add(
        self, item_type: str, unified_document_id: int, added_by: User
    ) -> FeaturedItem:
        """Add an open RFP or proposal to the end of its Featured list."""
        self._check_item_type(item_type)
        with transaction.atomic():
            rows = FeaturedItem.objects.select_for_update().filter(item_type=item_type)
            # Evaluate to take the row locks before reading the max position.
            list(rows.values_list("id", flat=True))

            if rows.filter(unified_document_id=unified_document_id).exists():
                raise FeaturedItemError("This item is already featured.")
            is_open = (
                ResearchhubUnifiedDocument.objects.filter(pk=unified_document_id)
                .filter(self._open_document_q(item_type))
                .exists()
            )
            if not is_open:
                raise FeaturedItemError(self._not_open_message(item_type))

            max_position = rows.aggregate(value=Max("position"))["value"] or 0
            try:
                with transaction.atomic():
                    item = FeaturedItem.objects.create(
                        item_type=item_type,
                        unified_document_id=unified_document_id,
                        position=max_position + 1,
                        added_by=added_by,
                    )
            except IntegrityError as error:
                raise FeaturedItemError("This item is already featured.") from error

            self._invalidate_on_commit(item_type)
        return item

    def remove(self, featured_item_id: int) -> None:
        """Remove an item from the Featured list. Raises DoesNotExist if missing."""
        with transaction.atomic():
            item = FeaturedItem.objects.select_for_update().get(pk=featured_item_id)
            item_type = item.item_type
            item.delete()
            self._invalidate_on_commit(item_type)

    def reorder(self, item_type: str, ids: list[int]) -> list[FeaturedItem]:
        """Set the order of the open items of one type.

        ``ids`` must hold every item ``list_items`` returns, each once. Items
        that are no longer open keep their relative order after the open ones,
        so they come back in place if their RFP or proposal reopens.
        """
        self._check_item_type(item_type)
        with transaction.atomic():
            rows = list(
                FeaturedItem.objects.select_for_update()
                .filter(item_type=item_type)
                .order_by("position", "id")
            )
            open_ids = set(self.list_items(item_type).values_list("id", flat=True))
            if len(ids) != len(set(ids)) or set(ids) != open_ids:
                raise FeaturedItemError(
                    "The list changed while you were editing. Reload and try again."
                )

            by_id = {row.id: row for row in rows}
            closed = [row for row in rows if row.id not in open_ids]
            ordered = [by_id[item_id] for item_id in ids] + closed
            changed = []
            for position, row in enumerate(ordered, start=1):
                if row.position != position:
                    row.position = position
                    changed.append(row)
            if changed:
                FeaturedItem.objects.bulk_update(changed, ["position", "updated_date"])
                self._invalidate_on_commit(item_type)

        return list(self.list_items(item_type))

    @staticmethod
    def _check_item_type(item_type: str) -> None:
        if item_type not in (FeaturedItem.RFP, FeaturedItem.PROPOSAL):
            raise FeaturedItemError(f"Unknown featured item type: {item_type}.")

    @staticmethod
    def _open_document_q(item_type: str, prefix: str = "") -> Q:
        """Match unified documents of the right kind that a public feed shows as open.

        RFP: a GRANT post that is not removed, with an open grant that has not
        ended. Proposal: a public, approved PREREGISTRATION post that is not
        removed, with an open fundraise.
        """
        field = f"{prefix}__" if prefix else ""
        document_ref = OuterRef(prefix or "pk")
        now = timezone.now()

        if item_type == FeaturedItem.RFP:
            open_grant = Grant.objects.filter(
                unified_document=document_ref, status=Grant.OPEN
            ).filter(Q(end_date__isnull=True) | Q(end_date__gt=now))
            return Q(
                **{f"{field}document_type": GRANT, f"{field}is_removed": False}
            ) & Q(Exists(open_grant))

        open_fundraise = Fundraise.objects.filter(
            unified_document=document_ref, status=Fundraise.OPEN
        )
        return Q(
            **{
                f"{field}document_type": PREREGISTRATION,
                f"{field}is_removed": False,
                f"{field}is_public": True,
                f"{field}status": ResearchhubUnifiedDocument.APPROVED,
            }
        ) & Q(Exists(open_fundraise))

    @staticmethod
    def _not_open_message(item_type: str) -> str:
        if item_type == FeaturedItem.RFP:
            return "Only open RFPs can be featured."
        return "Only open, public proposals can be featured."

    def _invalidate_on_commit(self, item_type: str) -> None:
        invalidator = (
            self.grant_cache_invalidator
            if item_type == FeaturedItem.RFP
            else self.funding_cache_invalidator
        )
        transaction.on_commit(invalidator, robust=True)
