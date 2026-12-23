import logging
import time
from datetime import timedelta
from typing import Any

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.utils import timezone

import utils.locking as lock
from feed.models import FeedEntry
from feed.serializers import serialize_feed_item, serialize_feed_metrics
from paper.related_models.paper_model import Paper
from paper.tasks.figure_tasks import trigger_figure_extraction_for_paper
from paper.utils import pdf_copyright_allows_display
from researchhub.celery import app
from researchhub_document.related_models.constants.document_type import CHANGELOG
from researchhub_document.related_models.researchhub_post_model import ResearchhubPost
from researchhub_document.related_models.researchhub_unified_document_model import (
    ResearchhubUnifiedDocument,
)
from user.models import User
from user.related_models.author_model import Author

logger = logging.getLogger(__name__)

FUNDING_FEED_WARM_LOCK = lock.name("warm_funding_feed_cache")


# Default content types for hot score refresh
def _get_default_content_types():
    return [
        ContentType.objects.get_for_model(Paper),
        ContentType.objects.get_for_model(ResearchhubPost),
    ]


@app.task
def create_feed_entry(
    item_id,
    item_content_type_id,
    action,
    hub_ids=None,
    user_id=None,
):
    # Get the ContentType objects
    item_content_type = ContentType.objects.get(id=item_content_type_id)

    # Get the actual model instances
    if item_content_type.model_class() is ResearchhubPost:
        item = ResearchhubPost.objects.select_related(
            "unified_document__document_filter"
        ).get(pk=item_id)
    else:
        item = item_content_type.get_object_for_this_type(id=item_id)
    user = User.objects.get(id=user_id) if user_id else None

    unified_document = _get_unified_document(item, item_content_type)

    # Suppress feed entries for items attached to a private unified document.
    # Covers posts, comments, bounties, and fundraise contributions in one place.
    if unified_document is not None:
        if not unified_document.is_public:
            return None
        if unified_document.is_rfp_excluded_from_feed:
            return None

    # Changelogs are listed on the changelog page only, never in feeds.
    if unified_document is not None and unified_document.document_type == CHANGELOG:
        return None

    # Defense-in-depth: never publish a work still awaiting moderation. The
    # publishing signals already defer these, but the task can be called directly.
    if (
        action == FeedEntry.PUBLISH
        and isinstance(item, (ResearchhubPost, Paper))
        and unified_document is not None
        and not unified_document.is_approved
    ):
        return None

    content = serialize_feed_item(item, item_content_type)
    if content is None:
        logger.warning(
            f"Unsupported content type for feed entry: {item_content_type.model} "
            f"(item_id={item_id}). Skipping."
        )
        return None

    metrics = serialize_feed_metrics(item, item_content_type)

    action_date = item.created_date
    if item_content_type.model == "fundingactivity":
        action_date = item.activity_date
    elif item_content_type.model == "fundraise":
        action_date = item.updated_date
    elif (
        action == FeedEntry.PUBLISH
        and item_content_type.model == "paper"
        and item.paper_publish_date
        and item.paper_publish_date <= timezone.now()
    ):
        action_date = item.paper_publish_date

    # Get authors for the item
    authors = _get_authors_for_item(item, item_content_type)

    if item_content_type.model == "paper":
        allows_display = pdf_copyright_allows_display(item)
    else:
        allows_display = True  # Non-papers default to True

    # Create and return the feed entry
    try:
        feed_entry, _ = FeedEntry.objects.update_or_create(
            content_type=item_content_type,
            object_id=item_id,
            action=action,
            defaults={
                "action_date": action_date,
                "content": content,
                "metrics": metrics,
                "unified_document": unified_document,
                "user": user,
                "pdf_copyright_allows_display": allows_display,
            },
        )
        if hub_ids:
            feed_entry.hubs.add(*hub_ids)
        feed_entry.authors.set(authors)
        return feed_entry
    except Exception as e:
        # Ignore error if feed entry already exists
        logger.warning(
            f"Failed to save feed entry for item_id={item_id} "
            f"content_type={item_content_type.model}: {e}"
        )


def publish_to_feed(item: ResearchhubPost | Paper, user_id: int | None = None) -> None:
    """Enqueue a PUBLISH feed entry for ``item`` once the transaction commits."""
    if item.unified_document.is_pool_document():
        return
    hub_ids = list(item.unified_document.hubs.values_list("id", flat=True))
    content_type_id = ContentType.objects.get_for_model(item).id
    transaction.on_commit(
        lambda: create_feed_entry.apply_async(
            args=(item.id, content_type_id, FeedEntry.PUBLISH, hub_ids, user_id),
            priority=1,
        )
    )


def refresh_feed_entry(feed_entry, skip_figure_extraction=False):
    content = serialize_feed_item(feed_entry.item, feed_entry.content_type)
    if content is None:
        logger.warning(
            "Unsupported content type for feed entry refresh: %s (feed_entry_id=%s). "
            "Skipping.",
            feed_entry.content_type.model,
            feed_entry.id,
        )
        return

    metrics = serialize_feed_metrics(feed_entry.item, feed_entry.content_type)

    # Get authors for the item
    authors = _get_authors_for_item(feed_entry.item, feed_entry.content_type)

    feed_entry.content = content
    feed_entry.metrics = metrics
    feed_entry.hot_score_v2 = feed_entry.calculate_hot_score_v2()
    feed_entry.save(update_fields=["content", "metrics", "hot_score_v2"])

    if (
        not skip_figure_extraction
        and feed_entry.content_type == ContentType.objects.get_for_model(Paper)
    ):
        trigger_figure_extraction_for_paper(feed_entry.item.id, feed_entry.hot_score_v2)

    # Update authors separately (ManyToMany field)
    feed_entry.authors.set(authors)

    # Refresh hubs from unified document
    unified_document = _get_unified_document(feed_entry.item, feed_entry.content_type)
    if unified_document:
        hub_ids = list(unified_document.hubs.values_list("id", flat=True))
        feed_entry.hubs.set(hub_ids)


@app.task
def refresh_feed_entry_by_id(feed_entry_id):
    feed_entry = FeedEntry.objects.get(id=feed_entry_id)
    refresh_feed_entry(feed_entry)


@app.task
def refresh_feed_entries_for_objects(
    item_id, item_content_type_id, skip_figure_extraction=False
):
    item_content_type = ContentType.objects.get(id=item_content_type_id)

    feed_entries = FeedEntry.objects.filter(
        object_id=item_id,
        content_type=item_content_type,
    )

    paper_entry = None
    for feed_entry in feed_entries:
        refresh_feed_entry(feed_entry, skip_figure_extraction=True)
        if (
            paper_entry is None
            and item_content_type == ContentType.objects.get_for_model(Paper)
        ):
            paper_entry = feed_entry

    if not skip_figure_extraction and paper_entry is not None:
        trigger_figure_extraction_for_paper(
            paper_entry.item.id, paper_entry.hot_score_v2
        )


@app.task
def update_feed_metrics(item_id, item_content_type_id, metrics):
    item_content_type = ContentType.objects.get(id=item_content_type_id)

    FeedEntry.objects.filter(
        object_id=item_id,
        content_type=item_content_type,
    ).update(metrics=metrics)


def _get_unified_document(
    item: Any, item_content_type: ContentType
) -> ResearchhubUnifiedDocument | None:
    """
    Extract unified document from different content types.

    Returns:
        ResearchhubUnifiedDocument or None if item type isnot supported.
    """
    match item_content_type.model:
        case "bounty" | "paper" | "researchhubpost" | "fundraise":
            doc = item.unified_document
        case "rhcommentmodel":
            doc = item.thread.unified_document
        case "purchase":
            # Contribution purchases point at Fundraise or FundingPool
            from purchase.models import FundingPool, Fundraise
            from purchase.related_models.purchase_model import Purchase

            if item.purchase_type == Purchase.FUNDING_POOL_CONTRIBUTION:
                try:
                    pool = FundingPool.objects.select_related(
                        "grant__unified_document"
                    ).get(id=item.object_id)
                    doc = getattr(pool.grant, "unified_document", None)
                except FundingPool.DoesNotExist:
                    doc = None
            else:
                try:
                    fundraise = Fundraise.objects.select_related(
                        "unified_document"
                    ).get(id=item.object_id)
                    doc = fundraise.unified_document
                except Fundraise.DoesNotExist:
                    doc = None
        case "usdfundraisecontribution":
            if item.funding_pool_id is not None:
                doc = getattr(item.funding_pool.grant, "unified_document", None)
            else:
                doc = item.fundraise.unified_document
        case "fundingactivity":
            doc = item.unified_document
        case _:
            doc = None

    return doc


def _get_authors_for_item(item: Any, item_content_type: ContentType) -> list[Author]:
    """
    Extract authors from different content types.

    Returns:
        List of Author objects associated with the item.
    """
    authors = []

    match item_content_type.model:
        case "paper" | "researchhubpost":
            # Papers and Posts have a ManyToMany relationship with authors
            if hasattr(item, "authors"):
                authors = list(item.authors.all())
        case "rhcommentmodel":
            # Comments have a created_by user with an author_profile
            if (
                hasattr(item, "created_by")
                and item.created_by
                and hasattr(item.created_by, "author_profile")
                and item.created_by.author_profile
            ):
                authors = [item.created_by.author_profile]
        case "purchase" | "usdfundraisecontribution":
            if (
                hasattr(item, "user")
                and item.user
                and hasattr(item.user, "author_profile")
                and item.user.author_profile
            ):
                authors = [item.user.author_profile]
        case "fundingactivity":
            if (
                hasattr(item, "funder")
                and item.funder
                and hasattr(item.funder, "author_profile")
                and item.funder.author_profile
            ):
                authors = [item.funder.author_profile]

    return authors


@app.task
def delete_feed_entry(
    item_id,
    item_content_type_id,
    hub_ids=None,
):
    item_content_type = ContentType.objects.get(id=item_content_type_id)

    feed_entries = FeedEntry.objects.filter(
        object_id=item_id,
        content_type=item_content_type,
    )

    if hub_ids:
        # drop hub relations
        for entry in feed_entries:
            entry.hubs.remove(*hub_ids)
            # if no hubs remain, delete the entry entirely
            if not entry.hubs.exists():
                entry.delete()
    else:
        feed_entries.delete()


@app.task
def refresh_feed_hot_scores():
    key = lock.name("refresh_feed_hot_scores")
    if not lock.acquire(key):
        logger.warning(f"Already locked {key}, skipping task")
        return False

    try:
        # Uses default 30-day lookback for papers and posts only
        stats = refresh_feed_hot_scores_batch(
            queryset=None,
            content_types=None,
        )
        logger.info(f"Refreshed hot scores: {stats}")
        return stats
    finally:
        lock.release(key)
        logger.info(f"Released lock {key}")


def refresh_feed_hot_scores_batch(
    queryset=None,
    batch_size=1000,
    days_back=30,
    content_types=None,
    progress_callback=None,
):
    """
    Refresh hot scores (v2) for feed entries with optional filtering.
    """
    start_time = time.time()

    # Build default queryset if none provided
    if queryset is None:
        queryset = FeedEntry.objects.all()

        # Apply date filter
        if days_back is not None:
            cutoff_date = timezone.now() - timedelta(days=days_back)
            queryset = queryset.filter(created_date__gte=cutoff_date)

        # Apply content type filter with defaults
        if content_types is None:
            content_types = _get_default_content_types()

        if content_types:
            queryset = queryset.filter(content_type__in=content_types)

    # Apply proper prefetching
    queryset = queryset.select_related(
        "content_type", "unified_document"
    ).prefetch_related("item")

    total_entries = queryset.count()
    processed = 0
    updated = 0
    errors = 0

    update_fields = ["hot_score_v2"]

    processed_papers = set()
    paper_content_type = ContentType.objects.get_for_model(Paper)

    # Process in batches
    for offset in range(0, total_entries, batch_size):
        entries_to_update = []

        # Process a batch of entries
        batch = list(queryset[offset : offset + batch_size])

        # Calculate hot scores for each entry in the batch
        for feed_entry in batch:
            try:
                if not feed_entry.item:
                    processed += 1
                    continue

                feed_entry.hot_score_v2 = feed_entry.calculate_hot_score_v2()
                entries_to_update.append(feed_entry)

            except Exception as e:
                errors += 1
                logger.error(f"Error calculating score for entry {feed_entry.id}: {e}")
                continue

        # Bulk update entries using Django ORM
        if entries_to_update:
            try:
                FeedEntry.objects.bulk_update(
                    entries_to_update, update_fields, batch_size=batch_size
                )
                updated += len(entries_to_update)

                for feed_entry in entries_to_update:
                    if (
                        feed_entry.content_type == paper_content_type
                        and feed_entry.item.id not in processed_papers
                    ):
                        trigger_figure_extraction_for_paper(
                            feed_entry.item.id, feed_entry.hot_score_v2
                        )
                        processed_papers.add(feed_entry.item.id)

            except Exception as e:
                errors += len(entries_to_update)
                logger.error(f"Error bulk updating batch: {e}")

        processed += len(batch)

        # Call progress callback if provided
        if progress_callback:
            progress_callback(processed, total_entries, updated, errors)
        else:
            logger.info(f"Processed {processed} of {total_entries} feed entries")

    duration = time.time() - start_time
    logger.info(
        f"Refreshed hot scores in {duration:.2f}s: "
        f"processed={processed}, updated={updated}, errors={errors}"
    )

    return {
        "processed": processed,
        "updated": updated,
        "errors": errors,
        "duration": duration,
    }


@app.task
def warm_activity_feed_cache():
    """Replace public activity-feed cache pages 1-20 with fresh payloads."""
    from feed.views.activity_feed_view import ActivityFeedViewSet

    start = time.time()
    ActivityFeedViewSet.warm_public_cache()
    logger.info(
        "Warmed activity feed cache pages in %.2fs",
        time.time() - start,
    )


@app.task
def warm_grant_feed_cache():
    """Replace Grant homepage ``:public`` / ``:admin`` keys."""
    from feed.views.grant_feed_view import GrantFeedViewSet

    start = time.time()
    GrantFeedViewSet.warm_homepage_cache()
    logger.info(
        "Warmed grant feed cache pages in %.2fs",
        time.time() - start,
    )


@app.task
def warm_funding_feed_cache():
    """Replace Funding homepage ``:public`` / ``:admin`` keys."""
    from feed.views.funding_feed_view import FundingFeedViewSet

    lease = lock.Lease(FUNDING_FEED_WARM_LOCK, timeout=60)
    if not lease.acquire():
        logger.info("Funding feed cache warm already running, skipping")
        return

    try:
        start = time.time()
        if not FundingFeedViewSet.warm_homepage_cache(should_continue=lease.renew):
            logger.warning("Funding feed cache warm lost its lock, stopping")
            return
        logger.info(
            "Warmed funding feed cache pages in %.2fs",
            time.time() - start,
        )
    finally:
        lease.release()
