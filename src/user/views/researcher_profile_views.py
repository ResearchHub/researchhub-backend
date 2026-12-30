from requests import HTTPError, RequestException
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from institution.search_service import (
    InstitutionSearchError,
    InstitutionSearchService,
)
from user.models import ResearcherProfile
from user.services.researcher_profile_service import (
    AUTHOR_ID,
    MAX_AUTHOR_PAGE,
    MAX_SELECTED_AUTHORS,
    AuthorNotFoundError,
    ResearcherProfileService,
    SelectionConflictError,
    SelectionLimitError,
)
from user.throttles import (
    OpenAlexPublicationsThrottle,
    ResearcherProfileSearchThrottle,
    ResearcherProfileWriteThrottle,
)


class SearchSerializer(serializers.Serializer):
    q = serializers.CharField(min_length=2, max_length=150)
    page = serializers.IntegerField(min_value=1, max_value=MAX_AUTHOR_PAGE, default=1)
    institution_id = serializers.RegexField(r"\AI[0-9]{1,31}\Z", required=False)


class SelectionSerializer(serializers.Serializer):
    """The account's OpenAlex records, primary first; empty disconnects them."""

    openalex_author_ids = serializers.ListField(
        child=serializers.RegexField(AUTHOR_ID, max_length=32),
        max_length=MAX_SELECTED_AUTHORS,
    )

    mode = serializers.ChoiceField(choices=("replace", "append"), default="replace")
    expected_ids = serializers.ListField(
        child=serializers.RegexField(AUTHOR_ID, max_length=32),
        max_length=MAX_SELECTED_AUTHORS,
        required=False,
    )

    def validate_openalex_author_ids(self, value):
        return list(dict.fromkeys(value))


def _not_found():
    return Response(
        {"detail": "OpenAlex author not found."},
        status=status.HTTP_400_BAD_REQUEST,
    )


def _unavailable():
    return Response(
        {"detail": "OpenAlex is temporarily unavailable."},
        status=status.HTTP_503_SERVICE_UNAVAILABLE,
    )


class OpenAlexLookupView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [ResearcherProfileSearchThrottle]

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


class OpenAlexAuthorSearchView(OpenAlexLookupView):
    empty_result = {"results": [], "has_more": False}

    def get(self, request):
        serializer = SearchSerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        return Response(
            ResearcherProfileService().search(request.user, **serializer.validated_data)
        )


class OpenAlexOrcidView(OpenAlexLookupView):
    empty_result = {"author": None}

    def get(self, request):
        return Response(
            {"author": ResearcherProfileService().orcid_suggestion(request.user)}
        )


class OpenAlexInstitutionView(OpenAlexLookupView):
    empty_result = {"results": []}

    def get(self, request):
        try:
            results = InstitutionSearchService().search(
                request.query_params.get("q", "")
            )
        except ValueError as exc:
            raise serializers.ValidationError({"q": str(exc)}) from exc
        return Response({"results": results})


class OpenAlexPublicationsView(OpenAlexLookupView):
    throttle_classes = [OpenAlexPublicationsThrottle]
    empty_result = {"titles": []}

    def get(self, request, author_id):
        if not AUTHOR_ID.fullmatch(author_id):
            raise serializers.ValidationError(
                {"author_id": "Invalid OpenAlex author ID."}
            )
        return Response(
            {"titles": ResearcherProfileService().recent_publications(author_id)}
        )


class ResearcherProfileView(APIView):
    permission_classes = [IsAuthenticated]

    def get_throttles(self):
        if (
            self.request.method == "PATCH"
            and isinstance(self.request.data, dict)
            and self.request.data.get("openalex_author_ids")
        ):
            return [ResearcherProfileWriteThrottle()]
        return super().get_throttles()

    def get(self, request):
        authors = (
            ResearcherProfile.objects.filter(user=request.user)
            .values_list("authors", flat=True)
            .first()
        )
        return Response({"authors": authors or []})

    def patch(self, request):
        serializer = SelectionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            authors = ResearcherProfileService().select(
                request.user,
                data["openalex_author_ids"],
                append=data["mode"] == "append",
                expected_ids=data.get("expected_ids"),
            )
        except SelectionConflictError:
            return Response(
                {"detail": "Linked records changed. Reload before editing."},
                status=status.HTTP_409_CONFLICT,
            )
        except SelectionLimitError:
            return Response(
                {"detail": f"You can link up to {MAX_SELECTED_AUTHORS} records."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except AuthorNotFoundError:
            return _not_found()
        except RequestException as exc:
            if exc.response is not None and exc.response.status_code == 404:
                return _not_found()
            return _unavailable()
        return Response({"authors": authors})
