from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from purchase.models import DonateGgCoin
from user.permissions import IsModerator


class DonateGgCoinViewSet(viewsets.GenericViewSet):
    """Moderators mask a Donate.gg coin's name where RFP pages show it."""

    queryset = DonateGgCoin.objects.all()
    permission_classes = [IsModerator]

    @action(detail=True, methods=["post"])
    def censor(self, request, pk=None):
        """Body `{"censored": false}` shows the name again; the default masks it."""
        coin = self.get_object()
        censored = request.data.get("censored", True)
        if not isinstance(censored, bool):
            return Response(
                {"censored": "Must be true or false."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        coin.censored = censored
        coin.save(update_fields=["censored", "updated_date"])
        return Response({"id": coin.id, "censored": coin.censored})
