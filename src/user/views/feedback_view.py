import logging

from rest_framework import serializers, status
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from user.services.feedback_service import FeedbackDeliveryError, FeedbackService
from user.throttles import FeedbackThrottle

logger = logging.getLogger(__name__)

MAX_USER_AGENT_LENGTH = 300


class FeedbackSerializer(serializers.Serializer):
    message = serializers.CharField(max_length=5000)
    email = serializers.EmailField(required=False, allow_blank=True, default="")
    page = serializers.CharField(
        required=False, allow_blank=True, default="", max_length=500
    )


class FeedbackView(APIView):
    """
    Feedback about the site from anyone, signed in or not.
    """

    permission_classes = [AllowAny]
    throttle_classes = [FeedbackThrottle]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._feedback_service = FeedbackService()

    def post(self, request: Request) -> Response:
        serializer = FeedbackSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            self._feedback_service.send(
                **serializer.validated_data,
                user=request.user if request.user.is_authenticated else None,
                user_agent=request.headers.get("User-Agent", "")[
                    :MAX_USER_AGENT_LENGTH
                ],
            )
        except FeedbackDeliveryError:
            logger.exception("Could not deliver feedback")
            return Response(
                {"detail": "Your feedback couldn't be sent. Please try again."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return Response(status=status.HTTP_204_NO_CONTENT)
