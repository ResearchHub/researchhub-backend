from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import Signal, receiver

from ai_peer_review.services.key_insight_answers import (
    drop_answers_of_removed_review,
)
from ai_peer_review.services.review_bounty_points import (
    return_points_of_closed_bounty,
)
from ai_peer_review.tasks import (
    auto_run_proposal_review_for_grant_application,
    schedule_proposal_reviews_after_save,
)
from purchase.models import Grant, GrantApplication
from reputation.models import Bounty
from researchhub_comment.constants.rh_comment_thread_types import COMMUNITY_REVIEW
from researchhub_comment.models import RhCommentModel

preregistration_substantively_updated = Signal()


@receiver(
    preregistration_substantively_updated,
    dispatch_uid="ai_peer_review_on_prereg_substantively_updated",
)
def enqueue_proposal_review_after_prereg_substantive_update(
    sender, post_id: int, **kwargs
):
    """
    Schedule the guarded AI proposal review for all grants linked to this post,
    a delay after the save (``AI_REVIEW_SAVE_DELAY_SECONDS``).
    """

    def _enqueue(pid=post_id):
        schedule_proposal_reviews_after_save(pid)

    transaction.on_commit(_enqueue)


@receiver(
    post_save,
    sender=GrantApplication,
    dispatch_uid="ai_peer_review_auto_run_on_grant_application",
)
def trigger_proposal_reviews_on_grant_application(sender, instance, created, **kwargs):
    if not created or instance.grant.kind != Grant.Kind.RFP:
        return

    application_id = instance.id

    def _enqueue():
        auto_run_proposal_review_for_grant_application.delay(
            application_id, force=False
        )

    transaction.on_commit(_enqueue)


@receiver(
    post_save,
    sender=Bounty,
    dispatch_uid="ai_peer_review_return_points_of_closed_bounty",
)
def return_points_when_review_bounty_closes(sender, instance, **kwargs):
    """An expired or cancelled review bounty gives its points back."""
    if instance.bounty_type != Bounty.Type.REVIEW or instance.status not in (
        Bounty.EXPIRED,
        Bounty.CANCELLED,
    ):
        return
    return_points_of_closed_bounty(instance)


@receiver(
    post_save,
    sender=RhCommentModel,
    dispatch_uid="ai_peer_review_drop_answers_of_removed_review",
)
def drop_answers_when_review_is_removed(sender, instance, **kwargs):
    if instance.is_removed and instance.comment_type == COMMUNITY_REVIEW:
        drop_answers_of_removed_review(instance)
