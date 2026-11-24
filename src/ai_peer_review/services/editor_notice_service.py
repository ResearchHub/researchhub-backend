"""
Tell editors that an AI review and its key insights are ready: an in-app
notification to the hub editors of the proposal's hubs and one Slack post.
"""

import logging

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q

from ai_peer_review.models import (
    KeyInsightItemType,
    ProposalKeyInsight,
    ProposalReview,
    Status,
)
from hub.models import Hub
from notification.models import Notification
from notification.services import NotificationService
from researchhub_access_group.constants import (
    ASSISTANT_EDITOR,
    ASSOCIATE_EDITOR,
    SENIOR_EDITOR,
)
from researchhub_document.models import ResearchhubUnifiedDocument
from user.models import User
from utils.slack import SlackWebhookClient

logger = logging.getLogger(__name__)

_EDITOR_ACCESS_TYPES = (ASSISTANT_EDITOR, ASSOCIATE_EDITOR, SENIOR_EDITOR)


def get_proposal_hub_editors(unified_document: ResearchhubUnifiedDocument):
    """Users with an editor permission on any hub the proposal is in."""
    hub_ids = list(unified_document.hubs.values_list("id", flat=True))
    if not hub_ids:
        return User.objects.none()
    return User.objects.filter(
        Q(permissions__access_type__in=_EDITOR_ACCESS_TYPES),
        permissions__content_type=ContentType.objects.get_for_model(Hub),
        permissions__object_id__in=hub_ids,
        is_active=True,
    ).distinct()


def _slack_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class AIReviewReadyNoticeService:
    def __init__(
        self,
        notifications: NotificationService | None = None,
        slack: SlackWebhookClient | None = None,
    ) -> None:
        self.notifications = notifications or NotificationService()
        self.slack = slack or SlackWebhookClient(
            getattr(settings, "SLACK_EDITORS_WEBHOOK_URL", "")
        )

    def send(self, review_id: int) -> int:
        """
        Notify editors for a completed review whose key insights completed.
        Returns the number of in-app notifications created.
        """
        review = (
            ProposalReview.objects.select_related("unified_document", "grant")
            .filter(pk=review_id)
            .first()
        )
        if review is None or review.status != Status.COMPLETED:
            return 0
        key_insight = ProposalKeyInsight.objects.filter(proposal_review=review).first()
        if key_insight is None or key_insight.status != Status.COMPLETED:
            return 0

        ud = review.unified_document
        post = ud.posts.first()
        if post is None:
            return 0

        sent = self._notify_editors(review, post)
        self._post_to_slack(review, key_insight, post)
        return sent

    def _notify_editors(self, review: ProposalReview, post) -> int:
        action_user = User.objects.get_ai_expert_account() or review.created_by
        if action_user is None:
            logger.warning(
                "AI review ready: no action user for review %s; skipping notices",
                review.id,
            )
            return 0
        sent = 0
        for editor in get_proposal_hub_editors(review.unified_document):
            notification = self.notifications.try_send(
                Notification.AI_REVIEW_READY,
                recipient=editor,
                action_user=action_user,
                item=post,
                unified_document=review.unified_document,
            )
            if notification is not None:
                sent += 1
        return sent

    def _post_to_slack(
        self, review: ProposalReview, key_insight: ProposalKeyInsight, post
    ) -> bool:
        if not self.slack.is_configured:
            return False
        return self.slack.post(self.slack_text(review, key_insight, post))

    @staticmethod
    def slack_text(
        review: ProposalReview, key_insight: ProposalKeyInsight, post
    ) -> str:
        items = list(key_insight.items.values_list("item_type", flat=True))
        strengths = items.count(KeyInsightItemType.STRENGTH)
        weaknesses = items.count(KeyInsightItemType.WEAKNESS)
        title = _slack_escape((post.title or "Untitled proposal").strip())
        link = review.unified_document.frontend_view_link()
        score = (
            f"{review.overall_score_numeric}/5"
            if review.overall_score_numeric is not None
            else "n/a"
        )
        lines = [
            f"*AI review and key insights are ready:* <{link}|{title}>",
        ]
        if review.grant is not None:
            rfp = _slack_escape(review.grant.short_title or f"RFP {review.grant_id}")
            lines.append(f"RFP: {rfp}")
        lines.append(
            f"Score: {score} · {strengths} strengths · {weaknesses} weaknesses"
        )
        return "\n".join(lines)
