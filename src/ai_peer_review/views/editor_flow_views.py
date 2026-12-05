from django.db.models import Prefetch
from rest_framework.exceptions import NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from ai_peer_review.models import ProposalReview
from ai_peer_review.serializers import (
    VIEW_CONTEXT_KEY,
    ProposalKeyInsightItemSerializer,
    ProposalReviewSerializer,
)
from ai_peer_review.services.editor_flow import EditorFlowService
from ai_peer_review.services.key_insight_award import FIELD as OUTCOMES_FIELD
from ai_peer_review.services.key_insight_award import decide_points
from ai_peer_review.services.report_access import KeyInsightView
from ai_peer_review.services.review_bounty_points import (
    IDS_FIELD,
    QUESTIONS_FIELD,
    add_points_to_open_bounty,
)
from reputation.permissions import IsFoundationUser
from researchhub_document.models import ResearchhubUnifiedDocument
from user.permissions import IsModerator


def _review_or_404(review_id: int) -> ProposalReview:
    try:
        return ProposalReview.objects.select_related("grant").get(pk=review_id)
    except ProposalReview.DoesNotExist:
        raise NotFound("Proposal review not found.") from None


def _review_payload(review_id: int, request) -> dict:
    review = (
        ProposalReview.objects.select_related("grant", "key_insight")
        .prefetch_related(
            "key_insight__items__checks__user__author_profile",
            Prefetch(
                "unified_document",
                queryset=ResearchhubUnifiedDocument.objects.select_related(
                    "ai_peer_review_editorial_feedback"
                ),
            ),
        )
        .get(pk=review_id)
    )
    return ProposalReviewSerializer(review, context={"request": request}).data


def _body(request) -> dict:
    return request.data if isinstance(request.data, dict) else {}


class KeyInsightItemView(APIView):
    """
    PATCH /api/ai_peer_review/key-insight-items/<item_id>/

    ``{"state"?: "clear" | "needs_review" | "removed", "reviewer_question"?:
    "..." | null}``, or ``{"fix": "accept" | "dismiss"}`` to answer the AI's
    view that an update fixes the point. Editors and moderators, with the
    editor flow on.
    """

    permission_classes = [IsAuthenticated]

    def patch(self, request, item_id):
        item = EditorFlowService().update_item(item_id, request.user, _body(request))
        context = {VIEW_CONTEXT_KEY: KeyInsightView.FULL}
        return Response(ProposalKeyInsightItemSerializer(item, context=context).data)


class ProposalReviewFinishView(APIView):
    """POST /api/ai_peer_review/proposal-review/<review_id>/finish/ ("All clear")."""

    permission_classes = [IsAuthenticated]

    def post(self, request, review_id):
        EditorFlowService().finish(_review_or_404(review_id), request.user)
        return Response(_review_payload(review_id, request))


class ProposalReviewReopenView(APIView):
    """POST /api/ai_peer_review/proposal-review/<review_id>/reopen/"""

    permission_classes = [IsAuthenticated]

    def post(self, request, review_id):
        EditorFlowService().reopen(_review_or_404(review_id), request.user)
        return Response(_review_payload(review_id, request))


class KeyInsightFactView(APIView):
    """
    PATCH /api/ai_peer_review/proposal-review/<review_id>/facts/

    ``{"label": "Runs" | "Tests", "value": "..."}``. Editors, moderators and
    the proposal's authors, with the editor flow on.
    """

    permission_classes = [IsAuthenticated]

    def patch(self, request, review_id):
        EditorFlowService().edit_fact(
            _review_or_404(review_id), request.user, _body(request)
        )
        return Response(_review_payload(review_id, request))


class ReviewBountyPointsView(APIView):
    """
    POST /api/ai_peer_review/proposal-review/<review_id>/bounty-points/

    Adds points to the proposal's open review bounty: ``{"key_insight_item_ids":
    [..], "key_insight_questions"?: {"<id>": "..."}}``. The Foundation and
    moderators, as for opening a bounty, with the editor flow on.
    """

    permission_classes = [IsAuthenticated, IsFoundationUser | IsModerator]

    def post(self, request, review_id):
        body = _body(request)
        add_points_to_open_bounty(
            _review_or_404(review_id),
            request.user,
            body.get(IDS_FIELD),
            body.get(QUESTIONS_FIELD),
        )
        return Response(_review_payload(review_id, request))


class DecidePointsView(APIView):
    """
    POST /api/ai_peer_review/proposal-review/<review_id>/decide/

    ``{"key_insight_outcomes": [{"item_id": 12, "outcome": "confirmed" |
    "not_confirmed"}]}`` for points with reviewers' answers, without an
    award (a tip after the bounty expired, for example). The Foundation and
    moderators, as for awarding a bounty, with the editor flow on.
    """

    permission_classes = [IsAuthenticated, IsFoundationUser | IsModerator]

    def post(self, request, review_id):
        decide_points(
            _review_or_404(review_id),
            request.user,
            _body(request).get(OUTCOMES_FIELD),
        )
        return Response(_review_payload(review_id, request))
