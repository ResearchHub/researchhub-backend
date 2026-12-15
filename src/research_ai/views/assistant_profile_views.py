from requests import HTTPError, RequestException
from rest_framework import serializers, status
from rest_framework.response import Response
from rest_framework.views import APIView

from research_ai.models import AssistantProfile
from research_ai.services.assistant_profile_service import (
    AUTHOR_ID,
    MAX_AUTHOR_PAGE,
    AssistantProfileService,
    AuthorNotFoundError,
)
from research_ai.services.recruiting_chat.institution_search import (
    InstitutionSearchError,
    InstitutionSearchService,
)
from research_ai.throttles import (
    AssistantProfileSearchThrottle,
    AssistantProfileWriteThrottle,
    AssistantPublicationsThrottle,
)
from research_ai.views.assistant_chat_views import ASSISTANT_CHAT_PERMISSIONS


class SearchSerializer(serializers.Serializer):
    q = serializers.CharField(min_length=2, max_length=150)
    page = serializers.IntegerField(min_value=1, max_value=MAX_AUTHOR_PAGE, default=1)
    institution_id = serializers.RegexField(r"\AI[0-9]{1,31}\Z", required=False)


class SelectionSerializer(serializers.Serializer):
    openalex_author_id = serializers.RegexField(
        AUTHOR_ID, allow_null=True, max_length=32
    )


def _unavailable():
    return Response(
        {"detail": "OpenAlex is temporarily unavailable."},
        status=status.HTTP_503_SERVICE_UNAVAILABLE,
    )


class AssistantLookupView(APIView):
    permission_classes = ASSISTANT_CHAT_PERMISSIONS
    throttle_classes = [AssistantProfileSearchThrottle]

    def handle_exception(self, exc):
        if (
            isinstance(exc, HTTPError)
            and exc.response is not None
            and exc.response.status_code == 404
        ):
            return Response(self.empty_result)
        if isinstance(exc, (RequestException, InstitutionSearchError)):
            return _unavailable()
        return super().handle_exception(exc)


class AssistantAuthorSearchView(AssistantLookupView):
    empty_result = {"results": [], "has_more": False}

    def get(self, request):
        serializer = SearchSerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        return Response(
            AssistantProfileService().search(request.user, **serializer.validated_data)
        )


class AssistantOrcidView(AssistantLookupView):
    empty_result = {"author": None}

    def get(self, request):
        return Response(
            {"author": AssistantProfileService().orcid_suggestion(request.user)}
        )


class AssistantInstitutionView(AssistantLookupView):
    empty_result = {"results": []}

    def get(self, request):
        try:
            results = InstitutionSearchService().search(
                request.query_params.get("q", "")
            )
        except ValueError as exc:
            raise serializers.ValidationError({"q": str(exc)}) from exc
        return Response({"results": results})


class AssistantPublicationsView(AssistantLookupView):
    throttle_classes = [AssistantPublicationsThrottle]
    empty_result = {"titles": []}

    def get(self, request, author_id):
        if not AUTHOR_ID.fullmatch(author_id):
            raise serializers.ValidationError(
                {"author_id": "Invalid OpenAlex author ID."}
            )
        return Response(
            {"titles": AssistantProfileService().recent_publications(author_id)}
        )


class AssistantProfileView(APIView):
    permission_classes = ASSISTANT_CHAT_PERMISSIONS

    def get_throttles(self):
        if (
            self.request.method == "PATCH"
            and isinstance(self.request.data, dict)
            and self.request.data.get("openalex_author_id") is not None
        ):
            return [AssistantProfileWriteThrottle()]
        return super().get_throttles()

    def get(self, request):
        author = (
            AssistantProfile.objects.filter(user=request.user)
            .values_list("author", flat=True)
            .first()
        )
        return Response({"author": author})

    def patch(self, request):
        serializer = SelectionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            author = AssistantProfileService().select(
                request.user, serializer.validated_data["openalex_author_id"]
            )
        except (AuthorNotFoundError, RequestException) as exc:
            if isinstance(exc, RequestException) and (
                exc.response is None or exc.response.status_code != 404
            ):
                return _unavailable()
            return Response(
                {"detail": "OpenAlex author not found."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response({"author": author})
