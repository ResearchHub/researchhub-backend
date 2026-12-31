import json
import logging
from collections.abc import Iterator
from itertools import chain

import requests
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from discussion.constants.flag_reasons import NOT_SPECIFIED
from discussion.models import Flag, Vote
from discussion.views import censor
from feed.activity_feed_cache import schedule_activity_feed_cache_warm
from feed.models import FeedEntry
from note.models import Note, NoteContent
from notification.models import Notification
from paper.models import Paper
from purchase.models import Fundraise, Grant
from purchase.services.fundraise_service import FundraiseService
from reputation.models import Bounty
from researchhub.celery import app
from researchhub.services.storage_service import (
    SUPPORTED_ENTITIES,
    S3StorageService,
    object_key_from_url,
)
from researchhub_access_group.constants import ADMIN
from researchhub_comment.models import RhCommentModel
from researchhub_document.models import ResearchhubUnifiedDocument
from review.models.review_model import Review
from user.editor_payout_tasks import editor_daily_payout_task
from user.events import publish_user_reinstated, publish_user_suspended
from user.models import Author, Organization, User
from user.related_models.verdict_model import Verdict
from user.rsc_exchange_rate_record_tasks import rsc_exchange_rate_record_tasks

logger = logging.getLogger(__name__)


@app.task
def handle_spam_user_task(user_id, requestor=None):
    user = User.objects.filter(id=user_id).first()
    if not user:
        return

    logger.info(f"Removing content of spam user={user_id}")

    # Censor comments and cancel any bounties attached to them
    comments = user.created_researchhub_comment_rhcommentmodel.all()
    for comment in comments.iterator():
        comment.cancel_bounties()
        if requestor:
            comment.soft_delete_descendants()
            censor(comment)
            comment.refresh_related_discussion_count()

    # Remove papers and their unified documents
    papers = user.papers.all()
    papers.update(is_removed=True)
    ResearchhubUnifiedDocument.all_objects.filter(paper__in=papers).update(
        is_removed=True
    )

    # Remove posts (discussions, questions, preregistrations, grants, etc.)
    posts = user.created_posts.all()
    post_unified_docs = ResearchhubUnifiedDocument.all_objects.filter(
        posts__in=posts
    ).distinct()
    post_unified_docs.update(is_removed=True)

    # Hide all activity feed actions
    user.actions.update(display=False, is_removed=True)

    # Remove notes
    ResearchhubUnifiedDocument.all_objects.filter(note__created_by=user).update(
        is_removed=True
    )

    # Cancel any remaining open bounties the user created on other users' content
    for bounty in user.bounties.filter(status__in=[Bounty.OPEN, Bounty.ASSESSMENT]):
        bounty.close(Bounty.CANCELLED)

    # Soft-delete reviews
    now = timezone.now()
    Review.objects.filter(created_by=user).update(
        is_removed=True, is_public=False, is_removed_date=now
    )

    # Close open fundraises and refund escrowed RSC to contributors
    fundraise_service = FundraiseService()
    for fundraise in user.fundraises.filter(status=Fundraise.OPEN).select_related(
        "escrow"
    ):
        fundraise_service.close_fundraise(fundraise)

    # Close open grants (RFPs)
    user.grants.filter(status=Grant.OPEN).update(status=Grant.CLOSED)

    # Purge feed entries and notifications
    FeedEntry.objects.filter(user=user).delete()
    Notification.objects.filter(action_user=user).delete()

    # Resolve any open moderation flags on the user's content
    _resolve_open_flags_for_user(user, requestor)
    schedule_activity_feed_cache_warm()

    # Quarantine S3 objects backing the user's content
    _quarantine_user_files(user)

    publish_user_suspended(sender=User, user_id=user.id)


def _resolve_open_flags_for_user(user, requestor=None):
    """Create verdicts for all open flags on the user's content."""
    comment_ct = ContentType.objects.get(model="rhcommentmodel")
    post_ct = ContentType.objects.get(model="researchhubpost")
    paper_ct = ContentType.objects.get(model="paper")

    open_flags = Flag.objects.filter(verdict__isnull=True).filter(
        Q(
            content_type=comment_ct,
            object_id__in=RhCommentModel.all_objects.filter(
                created_by=user
            ).values_list("id", flat=True),
        )
        | Q(
            content_type=post_ct,
            object_id__in=user.created_posts.values_list("id", flat=True),
        )
        | Q(
            content_type=paper_ct,
            object_id__in=user.papers.values_list("id", flat=True),
        )
    )

    flags = list(open_flags)
    if not flags:
        return

    if requestor is None:
        requestor = User.objects.get_community_account()

    Flag.objects.filter(id__in=[f.id for f in flags]).update(
        verdict_created_date=timezone.now()
    )
    Verdict.objects.bulk_create(
        [
            Verdict(
                created_by=requestor,
                flag=flag,
                verdict_choice=flag.reason_choice or NOT_SPECIFIED,
                is_content_removed=True,
            )
            for flag in flags
        ]
    )


def _user_file_keys(user: User) -> Iterator[str]:
    """
    Yield the S3 object keys for all files of the given user's content.
    """
    for paper in user.papers.iterator():
        if paper.file:
            yield paper.file.name
        # User-uploaded papers reference their PDF in our bucket via `pdf_url`
        if pdf_key := object_key_from_url(paper.pdf_url):
            yield pdf_key

    for post in user.created_posts.iterator():
        if post.discussion_src:
            yield post.discussion_src.name

    comments = RhCommentModel.all_objects.filter(created_by=user)
    for comment in comments.iterator():
        if comment.comment_content_src:
            yield comment.comment_content_src.name

    yield from _profile_image_keys(user)
    yield from _organization_cover_image_keys(user)
    yield from _presigned_upload_keys(user)


def _profile_image_keys(user: User) -> Iterator[str]:
    names = Author.all_objects.filter(user=user).values_list("profile_image", flat=True)
    for name in names:
        if name and "://" not in name:
            yield name


def _organization_cover_image_keys(user: User) -> Iterator[str]:
    organizations = Organization.objects.filter(
        Q(user=user) | Q(permissions__user=user, permissions__access_type=ADMIN)
    ).distinct()
    for organization in organizations.iterator():
        if not organization.cover_image:
            continue
        has_other_admin = (
            organization.permissions.filter(access_type=ADMIN, user__isnull=False)
            .exclude(user=user)
            .exists()
        )
        if organization.user_id == user.id or not has_other_admin:
            yield organization.cover_image.name


def _presigned_upload_keys(user: User) -> set[str]:
    prefixes = tuple(
        f"uploads/{entity}s/users/{user.id}/" for entity in SUPPORTED_ENTITIES
    )
    references = chain(
        user.created_posts.values_list("image", "preview_img").iterator(),
        Note.objects.filter(created_by=user)
        .values_list("image", "preview_img")
        .iterator(),
        NoteContent.objects.filter(Q(created_by=user) | Q(note__created_by=user))
        .values_list("json", flat=True)
        .iterator(),
        RhCommentModel.all_objects.filter(created_by=user)
        .values_list("comment_content_json", flat=True)
        .iterator(),
    )
    keys = set()
    for reference in references:
        for value in _string_values(reference):
            key = object_key_from_url(value) or value
            if key.startswith(prefixes):
                keys.add(key)
    return keys


def _string_values(value) -> Iterator[str]:
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if item.lstrip().startswith(("{", "[")):
                try:
                    pending.append(json.loads(item))
                    continue
                except ValueError, RecursionError:
                    pass
            yield item
        elif isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list | tuple):
            pending.extend(item)


def _quarantine_user_files(user: User) -> None:
    """
    Move the S3 object of the user's content to quarantine.
    """
    storage_service = S3StorageService()
    for key in _user_file_keys(user):
        storage_service.quarantine_object(key)


def _restore_user_files(user: User) -> None:
    """
    Move the S3 object of the user's content out of quarantine back to
    its original location.
    """
    storage_service = S3StorageService()
    for key in _user_file_keys(user):
        storage_service.restore_object(key)


@app.task
def reinstate_user_task(user_id):
    user = User.objects.get(id=user_id)

    papers = Paper.objects.filter(uploaded_by=user)
    papers.update(is_removed=False)

    ResearchhubUnifiedDocument.all_objects.filter(paper__in=papers).update(
        is_removed=False
    )

    posts = user.created_posts.all()
    post_unified_docs = ResearchhubUnifiedDocument.all_objects.filter(
        posts__in=posts
    ).distinct()
    post_unified_docs.update(is_removed=False)

    # Restore comments
    RhCommentModel.all_objects.filter(created_by=user).update(
        is_removed=False, is_public=True, is_removed_date=None
    )

    # Restore actions
    user.actions.update(display=True, is_removed=False)

    # Restore notes
    ResearchhubUnifiedDocument.all_objects.filter(note__created_by=user).update(
        is_removed=False
    )

    # Restore reviews
    Review.all_objects.filter(created_by=user).update(
        is_removed=False, is_public=True, is_removed_date=None
    )

    # Restore quarantined S3 objects backing the user's content
    _restore_user_files(user)

    publish_user_reinstated(sender=User, user_id=user.id)


def get_latest_actions(cursor):
    Action = apps.get_model("user.Action")  # noqa: N806
    actions = Action.objects.all().order_by("-id")[cursor:]
    next_cursor = cursor + len(actions)
    return actions, next_cursor


def get_authored_paper_updates(author, latest_actions):
    updates = []
    papers = author.papers.all()
    for action in latest_actions:
        item = action.item

        if isinstance(item, Vote):
            if item.item.paper in papers:
                updates.append(action)
        else:
            if item.paper in papers:
                updates.append(action)
    return updates


@app.task
def execute_editor_daily_payout_task():
    result = editor_daily_payout_task()
    logger.info("Completed editor_daily_payout_task with result: %s", result)
    return result


@app.task(
    autoretry_for=(requests.RequestException,),
    max_retries=3,
    retry_backoff=60,
    retry_backoff_max=600,
)
def execute_rsc_exchange_rate_record_tasks():
    result = rsc_exchange_rate_record_tasks()
    logger.info("Completed rsc_exchange_rate_record_tasks with result: %s", result)


@app.task
def invalidate_author_profile_caches(_ignore, author_id):
    """
    Invalidates all caches related to an author profile.
    This task is designed to be called from a chain when other tasks complete.
    Celery requires the first argument to be the result of the previous task.
    It is ignored in this case.
    """
    cache.delete(f"author-{author_id}-overview")
    cache.delete(f"author-{author_id}-profile")
    cache.delete(f"author-{author_id}-publications")
    cache.delete(f"author-{author_id}-profile-summary")
    cache.delete(f"author-{author_id}-funding-given")
