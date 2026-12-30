from django.http import Http404
from requests import RequestException
from rest_framework import serializers, status
from rest_framework.response import Response
from rest_framework.views import APIView

from research_ai.models import AgentExecution, OpenAlexCardDecision
from research_ai.services.notebook_chat.openalex_decisions import (
    InvalidCardError,
    OpenAlexDecisionService,
)
from research_ai.views.assistant_chat_views import ASSISTANT_CHAT_PERMISSIONS
from user.services.researcher_profile_service import (
    AUTHOR_ID,
    MAX_SELECTED_AUTHORS,
    AuthorNotFoundError,
    SelectionConflictError,
    SelectionLimitError,
)
from user.throttles import ResearcherProfileWriteThrottle


class CardDecisionSerializer(serializers.Serializer):
    intent = serializers.ChoiceField(choices=OpenAlexCardDecision.Intent.choices)
    choices = serializers.DictField(child=serializers.BooleanField(), allow_empty=False)
    expected_ids = serializers.ListField(
        child=serializers.RegexField(AUTHOR_ID, max_length=32),
        max_length=MAX_SELECTED_AUTHORS,
    )

    def validate_choices(self, value):
        if sum(value.values()) > MAX_SELECTED_AUTHORS:
            raise serializers.ValidationError("Too many selected records.")
        return value


class OpenAlexDecisionView(APIView):
    permission_classes = ASSISTANT_CHAT_PERMISSIONS
    throttle_classes = [ResearcherProfileWriteThrottle]

    def post(self, request, execution_id):
        serializer = CardDecisionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            result = OpenAlexDecisionService().confirm(
                request.user, execution_id, **serializer.validated_data
            )
        except AgentExecution.DoesNotExist as exc:
            raise Http404 from exc
        except InvalidCardError as exc:
            raise serializers.ValidationError(
                "This suggestion is unavailable."
            ) from exc
        except SelectionConflictError:
            return Response(
                {"detail": "Linked records changed."}, status=status.HTTP_409_CONFLICT
            )
        except (AuthorNotFoundError, SelectionLimitError) as exc:
            raise serializers.ValidationError("Check your selected records.") from exc
        except RequestException:
            return Response(
                {"detail": "OpenAlex is temporarily unavailable."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response(result)
