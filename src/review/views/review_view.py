from django.contrib.contenttypes.models import ContentType
from rest_framework import viewsets
from rest_framework.filters import OrderingFilter
from rest_framework.permissions import IsAuthenticatedOrReadOnly
from rest_framework.response import Response

from ai_peer_review.services.editor_flow import document_in_editor_flow
from analytics.amplitude import track_event
from discussion.views import ReactionViewActionMixin
from researchhub_document.models import ResearchhubUnifiedDocument
from researchhub_document.related_models.constants.document_type import (
    FILTER_PEER_REVIEWED,
)
from review.models.review_model import Review
from review.permissions import AllowedToUpdateReview
from review.serializers import ReviewSerializer


class ReviewViewSet(viewsets.ModelViewSet, ReactionViewActionMixin):
    serializer_class = ReviewSerializer

    permission_classes = [
        IsAuthenticatedOrReadOnly,
        AllowedToUpdateReview,
    ]
    filter_backends = (OrderingFilter,)
    order_fields = "__all__"
    queryset = Review.objects.all()
    ordering = ("-created_date",)
    ALLOWED_CONTENT_TYPES = [
        "rhcommentmodel",
    ]

    @track_event
    def create(self, request, *args, **kwargs):
        unified_document = ResearchhubUnifiedDocument.objects.get(id=args[0])
        request.data["created_by"] = request.user.id
        request.data["unified_document"] = unified_document.id

        if request.data.get("content_type") not in self.ALLOWED_CONTENT_TYPES:
            return Response({"detail": "Invalid content type"}, status=400)

        request.data["content_type"] = ContentType.objects.get(
            model=request.data.get("content_type", None)
        ).id

        response = super().create(request, *args, **kwargs)
        unified_document.update_filter(FILTER_PEER_REVIEWED)

        return response

    def perform_create(self, serializer):
        unified_document = serializer.validated_data.get("unified_document")
        serializer.save(
            counts_in_score=not document_in_editor_flow(
                getattr(unified_document, "id", None)
            )
        )
