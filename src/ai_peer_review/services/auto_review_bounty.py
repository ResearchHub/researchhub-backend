"""
The review bounty a proposal gets automatically, behind the editor flow
setting.

When key insights finish and the proposal has never had a review bounty, the
Foundation account opens one: $150 in RSC for 30 days, asking reviewers to
check every active weakness. A proposal gets one review bounty only, so later
runs never open another, and weaknesses found after it opened stay off it.
"""

import logging
from datetime import timedelta
from decimal import Decimal

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.utils import timezone

from ai_peer_review.models import (
    KeyInsightItemType,
    ProposalKeyInsightItem,
    ProposalReview,
    Status,
)
from ai_peer_review.services.editor_flow import editor_flow_enabled
from ai_peer_review.services.review_bounty_points import (
    _LINKABLE,
    MAX_POINTS,
    BountyPoints,
    add_points_to_bounty_text,
    link_new_bounty_points,
)
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from reputation.models import Bounty, Contribution
from reputation.tasks import create_contribution
from reputation.utils import deduct_bounty_fees
from reputation.views.bounty_view import _create_bounty, _create_bounty_checks
from researchhub_comment.constants.rh_comment_content_types import TIPTAP
from researchhub_comment.constants.rh_comment_thread_types import GENERIC_COMMENT
from researchhub_comment.models import RhCommentModel, RhCommentThreadModel
from researchhub_document.related_models.constants.document_type import (
    FILTER_BOUNTY_OPEN,
    FILTER_HAS_BOUNTY,
    SORT_BOUNTY_EXPIRATION_DATE,
    SORT_BOUNTY_TOTAL_AMOUNT,
    SORT_DISCUSSED,
)
from user.models import User

logger = logging.getLogger(__name__)

AMOUNT_USD = 150
LENGTH_DAYS = 30
INTRO = (
    "Peer review this proposal. Reviewers who answer the concerns below "
    "can be awarded this bounty."
)


def _weaknesses(review: ProposalReview) -> list[ProposalKeyInsightItem]:
    return list(
        ProposalKeyInsightItem.objects.select_for_update()
        .filter(
            key_insight__proposal_review=review,
            key_insight__status=Status.COMPLETED,
            item_type=KeyInsightItemType.WEAKNESS,
            state__in=_LINKABLE,
            inactive_reason="",
        )
        .order_by("order", "id")[:MAX_POINTS]
    )


def _amount_rsc() -> Decimal | None:
    try:
        return Decimal(round(RscExchangeRate.usd_to_rsc(AMOUNT_USD)))
    except AttributeError:
        return None


def open_auto_review_bounty(review_id: int) -> Bounty | None:
    """
    Open the proposal's review bounty with all its weaknesses, unless the
    setting is off or the proposal had a review bounty before. None when
    nothing was opened.
    """
    review = ProposalReview.objects.select_related("unified_document").get(pk=review_id)
    if not editor_flow_enabled(review):
        return None
    post = review.unified_document.posts.first()
    funder = User.objects.get_foundation_account()
    amount = _amount_rsc()
    if post is None or funder is None or amount is None:
        logger.warning(
            "auto review bounty: missing post, Foundation or rate, review=%s",
            review_id,
        )
        return None

    with transaction.atomic():
        # One run per proposal at a time, so two runs cannot both open one.
        ProposalReview.objects.select_for_update().filter(pk=review.pk).first()
        if Bounty.objects.filter(
            unified_document_id=review.unified_document_id,
            bounty_type=Bounty.Type.REVIEW,
            parent__isnull=True,
        ).exists():
            return None
        items = _weaknesses(review)
        if not items:
            return None

        funder = User.objects.select_for_update().get(pk=funder.pk)
        checked = _create_bounty_checks(funder, amount, RhCommentModel.__name__.lower())
        if not isinstance(checked, tuple):
            logger.warning(
                "auto review bounty: refused (%s), review=%s",
                checked.data.get("detail"),
                review_id,
            )
            return None
        amount, fee_amount, rh_fee, dao_fee, current_bounty_fee = checked

        points = BountyPoints(review=review, items=items)
        data = {
            "comment_content_type": TIPTAP,
            "comment_content_json": {
                "type": "doc",
                "content": [
                    {"type": "paragraph", "content": [{"type": "text", "text": INTRO}]}
                ],
            },
        }
        add_points_to_bounty_text(data, points)
        thread = RhCommentThreadModel.objects.create(
            content_type=ContentType.objects.get_for_model(post),
            object_id=post.id,
            thread_type=GENERIC_COMMENT,
            created_by=funder,
            updated_by=funder,
        )
        comment, _ = RhCommentModel.create_from_data(
            {
                **data,
                "thread": thread.id,
                "created_by": funder.id,
                "updated_by": funder.id,
                "comment_type": GENERIC_COMMENT,
            }
        )

        deduct_bounty_fees(funder, fee_amount, rh_fee, dao_fee, current_bounty_fee)
        bounty = _create_bounty(
            funder,
            {
                "bounty_type": Bounty.Type.REVIEW,
                "item_object_id": comment.id,
                "expiration_date": timezone.now() + timedelta(days=LENGTH_DAYS),
            },
            amount,
            fee_amount,
            current_bounty_fee,
            RhCommentModel.__name__.lower(),
            comment.id,
            rh_fee=rh_fee,
        )
        link_new_bounty_points(points, bounty, funder)

        unified_document = bounty.unified_document
        unified_document.update_filter(SORT_DISCUSSED)
        unified_document.update_filters(
            (
                FILTER_BOUNTY_OPEN,
                FILTER_HAS_BOUNTY,
                SORT_BOUNTY_EXPIRATION_DATE,
                SORT_BOUNTY_TOTAL_AMOUNT,
            )
        )
        transaction.on_commit(
            lambda: create_contribution.apply_async(
                (
                    Contribution.BOUNTY_CREATED,
                    {"app_label": "reputation", "model": "bounty"},
                    funder.id,
                    unified_document.id,
                    bounty.id,
                ),
                priority=1,
                countdown=10,
            )
        )
    return bounty
