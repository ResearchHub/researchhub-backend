from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from ai_peer_review.models import ProposalKeyInsightItem
from ai_peer_review.permissions import AIPeerReviewPermission
from ai_peer_review.serializers import (
    KeyInsightCheckSerializer,
    ProposalKeyInsightItemSerializer,
)
from ai_peer_review.services.key_insight_review_service import (
    KeyInsightReviewService,
)
from user.permissions import IsModerator, UserIsEditor


class KeyInsightItemView(APIView):
    """
    PATCH /api/ai_peer_review/key-insight-items/<item_id>/

    Editor mark on one key insight: ``state`` (clear, needs_review, removed)
    and optional ``reviewer_question``. Hub editors of the proposal's hubs
    and moderators only. Refused once the item is in review or decided.
    """

    permission_classes = [
        IsAuthenticated,
        AIPeerReviewPermission,
        UserIsEditor | IsModerator,
    ]

    def patch(self, request, item_id):
        data = request.data if isinstance(request.data, dict) else {}
        if "state" not in data and "reviewer_question" not in data:
            return Response(
                {"detail": "Send state and/or reviewer_question."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        item = KeyInsightReviewService().set_editor_state(
            item_id,
            request.user,
            state=data.get("state"),
            reviewer_question=data.get("reviewer_question"),
            reviewer_question_given="reviewer_question" in data,
        )
        item = ProposalKeyInsightItem.objects.prefetch_related(
            "checks__user__author_profile"
        ).get(pk=item.pk)
        return Response(ProposalKeyInsightItemSerializer(item).data)


class KeyInsightChecksView(APIView):
    """
    POST /api/ai_peer_review/key-insight-checks/

    The review author's verdicts on the key insights the bounty asked about:
    ``{"comment_id": 1, "checks": [{"item_id": 2, "verdict": "agree",
    "note": "..."}]}``. Re-posting replaces the verdicts for that comment.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        checks = KeyInsightReviewService().save_checks(
            request.user, data.get("comment_id"), data.get("checks")
        )
        return Response(
            KeyInsightCheckSerializer(checks, many=True).data,
            status=status.HTTP_201_CREATED,
        )
