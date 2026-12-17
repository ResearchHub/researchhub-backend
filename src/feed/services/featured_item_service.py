from collections.abc import Callable

from django.db import connection, transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone

from feed.models import FeaturedItem
from purchase.models import Fundraise, Grant
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
)
from researchhub_document.related_models.researchhub_unified_document_model import (
    ResearchhubUnifiedDocument,
)
from user.models import User


def _invalidate_grant_feed_cache() -> None:
    # Imported here: feed.views imports the Featured view, which imports this
    # module, so a top-level import would be circular.
    from feed.views.grant_cache_mixin import GrantCacheMixin

    GrantCacheMixin.invalidate_grant_feed_cache()


def _invalidate_funding_feed_cache() -> None:
    from feed.views.funding_cache_mixin import FundingCacheMixin

    FundingCacheMixin.invalidate_funding_feed_cache()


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
            grant_cache_invalidator or _invalidate_grant_feed_cache
        )
        self.funding_cache_invalidator = (
            funding_cache_invalidator or _invalidate_funding_feed_cache
        )

    def list_items(self, item_type: str) -> QuerySet[FeaturedItem]:
        """Featured items of one type that are still open, in position order."""
        self._check_item_type(item_type)
        return (
            FeaturedItem.objects.filter(item_type=item_type)
            .filter(self._open_document_q(item_type, "unified_document"))
            .select_related("unified_document")
            .prefetch_related(
                "unified_document__posts__created_by__author_profile",
                "unified_document__grants",
            )
            .order_by("position", "id")
        )

    def replace(
        self, item_type: str, unified_document_ids: list[int], added_by: User
    ) -> list[FeaturedItem]:
        """Make the open Featured list of one type exactly ``unified_document_ids``.

        One save from the moderator page: adds, removes and the new order go in
        together, so the homepage changes once. Every id must be an open item
        of this type, each once. Items that are no longer open stay after the
        open ones, so they come back in place if their RFP or proposal reopens.
        """
        self._check_item_type(item_type)
        if len(unified_document_ids) != len(set(unified_document_ids)):
            raise FeaturedItemError("An item is in the list twice.")

        with transaction.atomic():
            self._lock_item_type(item_type)
            rows = list(
                FeaturedItem.objects.select_for_update()
                .filter(item_type=item_type)
                .order_by("position", "id")
            )
            open_document_ids = set(
                ResearchhubUnifiedDocument.objects.filter(pk__in=unified_document_ids)
                .filter(self._open_document_q(item_type))
                .values_list("id", flat=True)
            )
            if len(open_document_ids) != len(unified_document_ids):
                raise FeaturedItemError(self._not_open_message(item_type))

            open_row_ids = set(self.list_items(item_type).values_list("id", flat=True))
            by_document = {row.unified_document_id: row for row in rows}
            wanted = set(unified_document_ids)

            removed = [
                row.id
                for row in rows
                if row.id in open_row_ids and row.unified_document_id not in wanted
            ]
            if removed:
                FeaturedItem.objects.filter(id__in=removed).delete()

            ordered = []
            created = False
            for document_id in unified_document_ids:
                row = by_document.get(document_id)
                if row is None:
                    row = FeaturedItem.objects.create(
                        item_type=item_type,
                        unified_document_id=document_id,
                        position=0,
                        added_by=added_by,
                    )
                    created = True
                ordered.append(row)
            closed = [
                row
                for row in rows
                if row.id not in open_row_ids and row.unified_document_id not in wanted
            ]

            changed = []
            for position, row in enumerate(ordered + closed, start=1):
                if row.position != position:
                    row.position = position
                    changed.append(row)
            if changed:
                FeaturedItem.objects.bulk_update(changed, ["position", "updated_date"])
            if removed or created or changed:
                self._invalidate_on_commit(item_type)

        return list(self.list_items(item_type))

    @staticmethod
    def _lock_item_type(item_type: str) -> None:
        """Hold a per-type lock until the transaction ends, so saves run one at a time.

        Row locks alone lock nothing while the list is empty, so two first
        saves could both start from no rows and merge.
        """
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                [f"feed.featured_item:{item_type}"],
            )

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
