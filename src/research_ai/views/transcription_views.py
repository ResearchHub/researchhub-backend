"""API for speaking into the chat composers instead of typing.

1. ``POST transcriptions/`` with the recording as multipart ``audio`` (16 kHz
   mono 16-bit WAV, up to three minutes) queues it: 202, ``pending``.
2. Poll ``GET transcriptions/<id>/`` until ``ready`` (with ``text``, empty when
   nothing was said) or ``failed``.

Transcripts are private to their speaker and short-lived: another user's id, or
an expired one, is a 404. Serves the assistant and Recruiting alike.
"""

from django.http import Http404
from rest_framework import status
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from research_ai.permissions import ResearchAIBudgetPermission
from research_ai.serializers import TranscriptionCreateSerializer
from research_ai.services.transcription_service import (
    MAX_BYTES,
    InvalidRecordingError,
    Transcription,
    TranscriptionEnqueueError,
    TranscriptionService,
)
from research_ai.services.usage_budget import UsageLimitExceededError
from research_ai.throttles import TranscriptionCreateThrottle


def _public(transcription: Transcription) -> dict:
    return {
        "id": transcription.id,
        "status": transcription.status,
        "text": transcription.text,
    }


class TranscriptionCreateView(APIView):
    """Queue a recording to be transcribed."""

    permission_classes = [IsAuthenticated, ResearchAIBudgetPermission]
    parser_classes = [MultiPartParser]
    throttle_classes = [TranscriptionCreateThrottle]

    def post(self, request):
        serializer = TranscriptionCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # One byte over the limit is enough to refuse an oversized upload.
        audio = serializer.validated_data["audio"].read(MAX_BYTES + 1)
        try:
            transcription = TranscriptionService().start(request.user, audio)
        except InvalidRecordingError as error:
            return Response(
                {"detail": str(error), "code": error.code},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except UsageLimitExceededError as error:
            return Response(
                {
                    "detail": "Daily AI usage limit reached.",
                    "code": error.code,
                    **error.status.as_dict(),
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        except TranscriptionEnqueueError:
            return Response(
                {
                    "detail": "Could not start transcribing.",
                    "code": "transcription_enqueue_failed",
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response(_public(transcription), status=status.HTTP_202_ACCEPTED)


class TranscriptionDetailView(APIView):
    """Read a recording's state and, once done, its words."""

    permission_classes = [IsAuthenticated, ResearchAIBudgetPermission]

    def get(self, request, transcription_id):
        transcription = TranscriptionService().get_for_user(
            request.user, str(transcription_id)
        )
        if transcription is None:
            raise Http404
        return Response(_public(transcription))
