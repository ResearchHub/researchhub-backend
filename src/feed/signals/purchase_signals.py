import logging
from functools import partial

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.utils import timezone

from feed.models import FeedEntry
from feed.tasks import create_feed_entry, refresh_feed_entry_by_id
from purchase.models import FundingPool, Fundraise, Grant
from purchase.related_models.grant_application_model import GrantApplication
from purchase.related_models.purchase_model import Purchase
from purchase.related_models.usd_fundraise_contribution_model import (
    UsdFundraiseContribution,
)
from researchhub_document.related_models.researchhub_post_model import ResearchhubPost

logger = logging.getLogger(__name__)


def _unified_document_for_contribution_purchase(instance: Purchase):
    """
    Resolve the parent unified document for a fundraise or funding-pool
    contribution purchase.
    """
    if instance.purchase_type == Purchase.FUNDRAISE_CONTRIBUTION:
        try:
            fundraise = Fundraise.objects.select_related("unified_document").get(
                id=instance.object_id
            )
        except Fundraise.DoesNotExist:
            logger.warning(
                "Fundraise %s not found for purchase %s",
                instance.object_id,
                instance.id,
            )
            return None

        if not fundraise.unified_document:
            logger.warning("No unified document found for fundraise %s", fundraise.id)
            return None
        return fundraise.unified_document

    if instance.purchase_type == Purchase.FUNDING_POOL_CONTRIBUTION:
        try:
            pool = FundingPool.objects.select_related("grant__unified_document").get(
                id=instance.object_id
            )
        except FundingPool.DoesNotExist:
            logger.warning(
                "FundingPool %s not found for purchase %s",
                instance.object_id,
                instance.id,
            )
            return None

        unified_document = getattr(pool.grant, "unified_document", None)
        if not unified_document:
            logger.warning(
                "No unified document found for funding pool %s (grant %s)",
                pool.id,
                pool.grant_id,
            )
            return None
        return unified_document

    return None


@receiver(post_save, sender=Purchase)
def handle_purchase_feed_entry(sender, instance, created, **kwargs):
    """
    Signal handler that refreshes feed entries when a purchase is created or updated.
    This ensures feed entries show the latest purchase information.

    For fundraise and funding-pool contributions, we also create a dedicated
    feed entry so the contribution appears as its own activity in the feed.
    """
    try:
        contribution_types = (
            Purchase.FUNDRAISE_CONTRIBUTION,
            Purchase.FUNDING_POOL_CONTRIBUTION,
        )
        if instance.purchase_type in contribution_types:
            unified_document = _unified_document_for_contribution_purchase(instance)
            if not unified_document:
                return

            if created:
                _create_contribution_feed_entry(instance, unified_document)
                if instance.purchase_type == Purchase.FUNDRAISE_CONTRIBUTION:
                    _maybe_create_fully_funded_feed_entry(instance.object_id)

            _refresh_document_feed_entries(unified_document)
        else:
            # For non-contribution purchases, use direct lookup
            feed_entries = FeedEntry.objects.filter(
                content_type=instance.content_type,
                object_id=instance.object_id,
            )

            if feed_entries.exists():
                # Update all matching feed entries
                tasks = [
                    partial(
                        refresh_feed_entry_by_id.apply_async,
                        args=(entry.id,),
                        priority=1,
                    )
                    for entry in feed_entries
                ]
                transaction.on_commit(lambda: [task() for task in tasks])

    except Exception:
        logger.exception("Error refreshing feed entries for purchase %s", instance.id)


@receiver(post_save, sender=UsdFundraiseContribution)
def handle_usd_contribution_feed_entry(sender, instance, created, **kwargs):
    """
    When a USD (DAF) contribution is created, create a feed entry for it and
    refresh the document's existing feed entries.

    - Direct gift to a proposal: entry on the proposal.
    - Gift to a funding pool: entry on the RFP, like RSC pool gifts.
    - Allocation from a pool gift: entry on the proposal credited to whoever
      allocated it, like an RSC pool distribution (whose audit Purchase is
      credited to the distributor). Refresh the RFP's entries too.
    """
    if not created:
        return

    try:
        if instance.funding_pool_id is not None:
            pool = FundingPool.objects.select_related("grant__unified_document").get(
                id=instance.funding_pool_id
            )
            unified_document = getattr(pool.grant, "unified_document", None)
            if not unified_document:
                logger.warning("No unified document found for funding pool %s", pool.id)
                return
            _create_contribution_feed_entry(instance, unified_document)
            _refresh_document_feed_entries(unified_document)
            return

        fundraise = instance.fundraise
        unified_document = fundraise.unified_document
        if not unified_document:
            logger.warning(f"No unified document found for fundraise {fundraise.id}")
            return

        if instance.source_contribution_id is None:
            _create_contribution_feed_entry(instance, unified_document)
        else:
            if instance.distributed_by_id is not None:
                _create_contribution_feed_entry(
                    instance, unified_document, user_id=instance.distributed_by_id
                )
            source = UsdFundraiseContribution.objects.select_related(
                "funding_pool__grant__unified_document"
            ).get(id=instance.source_contribution_id)
            pool_document = getattr(source.funding_pool.grant, "unified_document", None)
            if pool_document:
                _refresh_document_feed_entries(pool_document)

        _maybe_create_fully_funded_feed_entry(fundraise.id)
        _refresh_document_feed_entries(unified_document)

    except Exception:
        logger.exception(
            "Error handling feed entry for USD contribution %s", instance.id
        )


def _is_award_proposal_fundraise(fundraise: Fundraise) -> bool:
    """Return whether this fundraise belongs to an award-grant proposal.

    Award proposals use a goal of 0 and are paid by the grant creator, so a
    contribution must not be treated as the proposal reaching its goal.
    """
    return Grant.objects.filter(
        funding_mechanism=Grant.AWARD,
        applications__preregistration_post__unified_document_id=(
            fundraise.unified_document_id
        ),
    ).exists()


def _maybe_create_fully_funded_feed_entry(fundraise_id: int) -> None:
    """
    Create a Fundraise feed entry when a contribution pushes raised >= goal.

    Award proposals are excluded. Their goal is 0, so any creator payment
    would otherwise look fully funded.
    """

    def _create_fully_funded_feed_entry():
        try:
            fundraise = Fundraise.objects.select_related(
                "escrow", "unified_document"
            ).get(id=fundraise_id)
        except Fundraise.DoesNotExist:
            logger.warning(
                "Fundraise %s not found for fully-funded feed entry",
                fundraise_id,
            )
            return

        if fundraise.status != Fundraise.OPEN:
            return

        if _is_award_proposal_fundraise(fundraise):
            return

        if not fundraise.has_met_goal():
            return

        unified_document = fundraise.unified_document
        if not unified_document:
            logger.warning(
                "No unified document for fully-funded fundraise %s",
                fundraise.id,
            )
            return

        fundraise_ct = ContentType.objects.get_for_model(Fundraise)
        if FeedEntry.objects.filter(
            content_type=fundraise_ct,
            object_id=fundraise.id,
            action=FeedEntry.PUBLISH,
        ).exists():
            return

        # Bump updated_date so create_feed_entry action_date reflects "now".
        Fundraise.objects.filter(pk=fundraise.id).update(updated_date=timezone.now())

        hub_ids = list(unified_document.hubs.values_list("id", flat=True))
        create_feed_entry.apply_async(
            args=(
                fundraise.id,
                fundraise_ct.id,
                FeedEntry.PUBLISH,
                hub_ids,
                fundraise.created_by_id,
            ),
            priority=1,
        )

    def _create_if_fully_funded():
        try:
            _create_fully_funded_feed_entry()
        except Exception:
            logger.exception(
                "Error creating fully-funded feed entry for fundraise %s",
                fundraise_id,
            )

    transaction.on_commit(_create_if_fully_funded)


def _create_contribution_feed_entry(instance, unified_document, user_id=None):
    """
    Create a feed entry for a fundraise or funding-pool contribution, credited
    to ``user_id`` (default: the contribution's user).
    """
    user_id = user_id or instance.user_id
    content_type = ContentType.objects.get_for_model(instance)
    hub_ids = list(unified_document.hubs.values_list("id", flat=True))
    transaction.on_commit(
        lambda: create_feed_entry.apply_async(
            args=(
                instance.id,
                content_type.id,
                FeedEntry.PUBLISH,
                hub_ids,
                user_id,
            ),
            priority=1,
        )
    )


def _refresh_document_feed_entries(unified_document):
    """
    Refresh existing feed entries for a unified document.
    """
    feed_entries = FeedEntry.objects.filter(unified_document=unified_document)
    if feed_entries.exists():
        tasks = [
            partial(
                refresh_feed_entry_by_id.apply_async,
                args=(entry.id,),
                priority=1,
            )
            for entry in feed_entries
        ]
        transaction.on_commit(lambda: [task() for task in tasks])


@receiver(post_save, sender=GrantApplication)
def refresh_feed_entries_on_grant_application(sender, instance, created, **kwargs):
    """
    Signal handler that refreshes feed entries when a grant application is created or
    updated.
    This ensures feed entries show the latest application information for grants.
    """
    try:
        # Get the grant's unified document (the post the grant is related to)
        grant = instance.grant
        unified_document = grant.unified_document

        if not unified_document:
            return

        # Find feed entries for the post that the grant is related to
        post_content_type = ContentType.objects.get_for_model(ResearchhubPost)
        feed_entries = FeedEntry.objects.filter(
            unified_document=unified_document,
            content_type=post_content_type,
        )

        if not feed_entries.exists():
            return

        # Update all matching feed entries to reflect the new application data
        tasks = [
            partial(
                refresh_feed_entry_by_id.apply_async,
                args=(entry.id,),
                priority=1,
            )
            for entry in feed_entries
        ]
        transaction.on_commit(lambda: [task() for task in tasks])

    except Exception:
        logger.exception("Error refreshing feed entries for grant application")


@receiver(post_delete, sender=GrantApplication)
def refresh_feed_entries_on_grant_application_delete(sender, instance, **kwargs):
    """
    Signal handler that refreshes feed entries when a grant application is deleted.
    This ensures feed entries are updated to reflect the removal of the application.
    """
    try:
        # Get the grant's unified document (the post the grant is related to)
        grant = instance.grant
        unified_document = grant.unified_document

        if not unified_document:
            return

        # Find feed entries for the post that the grant is related to
        post_content_type = ContentType.objects.get_for_model(ResearchhubPost)
        feed_entries = FeedEntry.objects.filter(
            unified_document=unified_document,
            content_type=post_content_type,
        )

        if not feed_entries.exists():
            return

        # Update all matching feed entries to reflect the removed application
        tasks = [
            partial(
                refresh_feed_entry_by_id.apply_async,
                args=(entry.id,),
                priority=1,
            )
            for entry in feed_entries
        ]
        transaction.on_commit(lambda: [task() for task in tasks])

    except Exception:
        logger.exception(
            "Error refreshing feed entries for deleted grant application %s",
            instance.id,
        )
