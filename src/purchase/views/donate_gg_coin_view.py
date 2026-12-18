from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from purchase.models import DonateGgCoin
from user.permissions import IsModerator


class DonateGgCoinViewSet(viewsets.GenericViewSet):
    """Moderators hide a Donate.gg coin from RFP pages.

    A hidden coin's money still counts in the RFP's Donate.gg total, unnamed.
    """

    queryset = DonateGgCoin.objects.all()
    permission_classes = [IsModerator]

    @action(detail=True, methods=["post"])
    def hide(self, request, pk=None):
        """Body `{"hidden": false}` shows the coin again; the default hides it."""
        coin = self.get_object()
        hidden = request.data.get("hidden", True)
        if not isinstance(hidden, bool):
            return Response(
                {"hidden": "Must be true or false."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        coin.hidden = hidden
        coin.save(update_fields=["hidden", "updated_date"])
        return Response({"id": coin.id, "hidden": coin.hidden})
