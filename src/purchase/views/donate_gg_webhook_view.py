from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from purchase.services.donate_gg_webhook_service import (
    DonateGgWebhookService,
    InvalidDonateGgWebhookError,
)


class DonateGgWebhookView(APIView):
    """
    Receives Donate.gg events about RFPs listed there and refreshes their totals.

    POST /webhooks/donate-gg/
    """

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = []
    service_class = DonateGgWebhookService

    def post(self, request, *args, **kwargs):
        service = self.service_class()
        try:
            event = service.parse(request.headers, request.body)
        except InvalidDonateGgWebhookError:
            return Response(status=status.HTTP_400_BAD_REQUEST)
        if event is None:
            return Response(status=status.HTTP_401_UNAUTHORIZED)
        if event.get("type") == "webhook.test":
            return Response(
                status=status.HTTP_204_NO_CONTENT,
                headers={
                    "webhook-verification": service.verification_proof(event["id"])
                },
            )
        service.handle(event)
        return Response(status=status.HTTP_204_NO_CONTENT)
