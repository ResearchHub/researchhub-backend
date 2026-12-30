from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from feed.models import FeaturedItem
from feed.serializers import FeaturedItemSerializer
from feed.services.featured_item_service import FeaturedItemError, FeaturedItemService
from user.permissions import IsModerator


class _ReplaceFeaturedItemsSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=FeaturedItem.ITEM_TYPES)
    unified_document_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1), allow_empty=True
    )


class FeaturedItemViewSet(viewsets.ViewSet):
    """Moderators curate the homepage Featured order for RFPs and proposals."""

    permission_classes = [IsAuthenticated, IsModerator]

    def __init__(self, *args, service: FeaturedItemService | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.service = service or FeaturedItemService()

    def list(self, request):
        """GET /featured_items/?type=RFP: open featured items, in order."""
        item_type = (request.query_params.get("type") or "").upper()
        try:
            items = self.service.list_items(item_type)
        except FeaturedItemError as error:
            return _bad_request(error)
        return Response(FeaturedItemSerializer(items, many=True).data)

    @action(detail=False, methods=["put"], url_path="replace")
    def replace(self, request):
        """PUT {type, unified_document_ids}: the whole list, in order, saved at once."""
        payload = _ReplaceFeaturedItemsSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            items = self.service.replace(
                payload.validated_data["type"],
                payload.validated_data["unified_document_ids"],
                added_by=request.user,
            )
        except FeaturedItemError as error:
            return _bad_request(error)
        return Response(FeaturedItemSerializer(items, many=True).data)


def _bad_request(error: Exception) -> Response:
    return Response({"detail": str(error)}, status=400)
