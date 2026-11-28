"""API for ResearchHub Recruiting chats.

The chat routes mirror the assistant's under ``recruiting/chats/`` and reuse
its views with the recruiting service; the list routes add reading the list,
removing a person, and exporting it as CSV. Chats are private to their
creator, so another user's chat id is a 404. Access is ``RecruitingChatPermission``
(may onboard and has onboarded); budget admission applies to each message as
for the assistant. ``access/`` and ``onboarding/`` report and complete the
one-time recruiter onboarding.
"""

from django.http import Http404, HttpResponse
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from research_ai.permissions import (
    RecruitingChatPermission,
    RecruitingOnboardingPermission,
)
from research_ai.serializers import (
    RecruiterOnboardingSerializer,
    RecruitingAccessSerializer,
)
from research_ai.services.agent_persistence import AgentConversationBusyError
from research_ai.services.recruiting_chat.onboarding_service import (
    RecruiterOnboardingService,
    RecruitingUnavailableError,
)
from research_ai.services.recruiting_chat.service import RecruitingChatService
from research_ai.views.assistant_chat_views import (
    AssistantChatCancelView,
    AssistantChatDetailView,
    AssistantChatListCreateView,
    AssistantChatMessageView,
    _get_conversation_or_404,
)

RECRUITING_CHAT_PERMISSIONS = [IsAuthenticated, RecruitingChatPermission]


class RecruitingAccessView(APIView):
    """Whether the user is ready, needs onboarding, or may not use the tool."""

    permission_classes = [IsAuthenticated]
    service_class = RecruiterOnboardingService

    def get(self, request):
        access = self.service_class().access(request.user)
        return Response(RecruitingAccessSerializer(access).data)


class RecruitingOnboardingView(APIView):
    """Complete onboarding (201), or update company and hiring focus (200)."""

    permission_classes = [IsAuthenticated, RecruitingOnboardingPermission]
    service_class = RecruiterOnboardingService

    def post(self, request):
        serializer = RecruiterOnboardingSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            access, created = self.service_class().onboard(
                request.user,
                company=serializer.validated_data["company"],
                hiring_focus=serializer.validated_data["hiring_focus"],
            )
        except RecruitingUnavailableError as error:
            return Response(
                {"detail": str(error), "code": error.code},
                status=status.HTTP_403_FORBIDDEN,
            )
        return Response(
            RecruitingAccessSerializer(access).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class RecruitingChatListCreateView(AssistantChatListCreateView):
    """List the user's recruiting chats, or start a new one."""

    permission_classes = RECRUITING_CHAT_PERMISSIONS
    service_class = RecruitingChatService


class RecruitingChatDetailView(AssistantChatDetailView):
    """Read, rename or delete one chat; ``?activity=live`` is the polling form."""

    permission_classes = RECRUITING_CHAT_PERMISSIONS
    service_class = RecruitingChatService

    def delete(self, request, conversation_id):
        service = self.service_class()
        conversation = _get_conversation_or_404(service, request.user, conversation_id)
        try:
            service.delete_conversation(conversation)
        except AgentConversationBusyError:
            return Response(
                {"detail": "The assistant is still working on this conversation."},
                status=status.HTTP_409_CONFLICT,
            )
        return Response(status=status.HTTP_204_NO_CONTENT)


class RecruitingChatMessageView(AssistantChatMessageView):
    """Send a message to one chat; the turn runs asynchronously."""

    permission_classes = RECRUITING_CHAT_PERMISSIONS
    service_class = RecruitingChatService


class RecruitingChatCancelView(AssistantChatCancelView):
    """Stop one chat's in-flight turn."""

    permission_classes = RECRUITING_CHAT_PERMISSIONS
    service_class = RecruitingChatService


class RecruitingListView(APIView):
    """The chat's ranked list, with the people the user removed."""

    permission_classes = RECRUITING_CHAT_PERMISSIONS

    def get(self, request, conversation_id):
        service = RecruitingChatService()
        conversation = _get_conversation_or_404(service, request.user, conversation_id)
        return Response(service.get_list(conversation))


class RecruitingListPersonView(APIView):
    """Remove one person from the list; the agent cannot add them back."""

    permission_classes = RECRUITING_CHAT_PERMISSIONS

    def delete(self, request, conversation_id, openalex_id):
        service = RecruitingChatService()
        conversation = _get_conversation_or_404(service, request.user, conversation_id)
        summary = service.remove_person(conversation, openalex_id)
        if summary is None:
            raise Http404
        return Response(summary)


class RecruitingListExportView(APIView):
    """The list as a CSV download."""

    permission_classes = RECRUITING_CHAT_PERMISSIONS

    def get(self, request, conversation_id):
        service = RecruitingChatService()
        conversation = _get_conversation_or_404(service, request.user, conversation_id)
        response = HttpResponse(
            service.export_csv(conversation), content_type="text/csv; charset=utf-8"
        )
        response["Content-Disposition"] = (
            f'attachment; filename="recruiting-list-{conversation.id}.csv"'
        )
        return response
