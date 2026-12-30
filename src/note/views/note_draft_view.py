from rest_framework import status
from rest_framework.decorators import action
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from note.models import Note, NoteContent
from note.serializers.note_draft_serializer import (
    DRAFT_TYPES,
    PROPOSAL,
    RFP,
    DraftCreateSerializer,
    DraftEditSerializer,
    DraftListSerializer,
    DraftReadSerializer,
    DraftTitleSerializer,
    NoteDraftSerializer,
    draft_type,
    draft_url,
    is_published,
    live_rfp,
)
from note.services.grant_details_service import (
    DetailsPublishedError,
    DraftDetailsError,
    read_grant_details,
    update_grant_details,
)
from note.services.note_block_service import (
    InvalidBlockEditsError,
    NoteBlockService,
    NotePublishedError,
    StaleVersionError,
    VersionNotFoundError,
    VersionRequiredError,
)
from note.services.note_creation_service import NoteCreationService
from note.services.proposal_details_service import (
    ProposalDetailsError,
    ProposalPublishedError,
    read_proposal_details,
    update_proposal_details,
)
from note.throttles import NoteDraftThrottle
from oauth.authentication import DelegatedTokenAuthentication


class NoteDraftPagination(PageNumberPagination):
    page_size = 20


class NoteDraftViewSet(GenericViewSet):
    """
    ViewSet for managing RFP and proposal drafts from connected apps (AI
    assistants). Only API tokens with the `draft` scope can access these
    endpoints. Users can only see drafts they created and still have access to.
    """

    authentication_classes = [DelegatedTokenAuthentication.with_scopes("draft")]
    permission_classes = [IsAuthenticated]
    throttle_classes = [NoteDraftThrottle]
    pagination_class = NoteDraftPagination
    serializer_class = NoteDraftSerializer
    block_service = NoteBlockService()
    creation_service = NoteCreationService()

    def get_queryset(self):
        return (
            # A creator can lose access, e.g. to a workspace they left.
            Note.objects.accessible_to(self.request.user)
            .filter(
                created_by=self.request.user,
                document_type__in=DRAFT_TYPES.values(),
                unified_document__is_removed=False,
            )
            .select_related(
                "post__unified_document", "selected_grant__unified_document"
            )
            .prefetch_related(
                "post__unified_document__grants",
                "selected_grant__unified_document__posts",
            )
            .order_by("-updated_date", "-id")
        )

    def create(self, request):
        params = _validated(
            DraftCreateSerializer, request.data, context={"user": request.user}
        )
        note = self.creation_service.create_private_note(
            created_by=request.user,
            title=params["title"],
            document_type=DRAFT_TYPES[params["type"]],
            selected_grant=params.get("grant"),
        )
        return Response(NoteDraftSerializer(note).data, status=status.HTTP_201_CREATED)

    def list(self, request):
        requested = _validated(DraftListSerializer, request.query_params)["type"]
        queryset = self.get_queryset()
        if requested in DRAFT_TYPES:
            queryset = queryset.filter(document_type=DRAFT_TYPES[requested])
        page = self.paginate_queryset(queryset)
        return self.get_paginated_response(NoteDraftSerializer(page, many=True).data)

    def partial_update(self, request, pk=None):
        note = self.get_object()
        if refusal := _edit_refusal(note, request.user):
            return refusal
        title = _validated(DraftTitleSerializer, request.data)["title"]
        try:
            self.block_service.rename(note, title, allow_published=False)
        except NotePublishedError:
            return _published(note)
        return Response(NoteDraftSerializer(note).data)

    @action(detail=True, methods=["get"])
    def blocks(self, request, pk=None):
        note = self.get_object()
        params = _validated(DraftReadSerializer, request.query_params)
        version_id = params.get("version_id")
        try:
            result = self.block_service.read(
                note,
                start=params["start_block"],
                limit=params["max_blocks"],
                version_id=version_id,
            )
        except VersionRequiredError:
            return _error(
                "version_id is required when start_block is greater than 0; "
                "pass the version_id from the first read"
            )
        except VersionNotFoundError:
            return _error(
                f"version {version_id} is not a version of draft {note.id}; "
                "read from start_block 0 without version_id to get the latest"
            )
        except ValueError as exc:
            return _error(str(exc))
        return Response({**result, **_state(note)})

    @action(detail=True, methods=["post"])
    def edits(self, request, pk=None):
        note = self.get_object()
        if refusal := _edit_refusal(note, request.user):
            return refusal
        params = _validated(DraftEditSerializer, request.data)
        expected = params["expected_version_id"]
        try:
            version, block_count = self.block_service.edit(
                note,
                user=request.user,
                expected_version_id=expected,
                edits=params["edits"],
                created_via=NoteContent.CREATED_VIA_MCP,
                allow_published=False,
            )
        except NotePublishedError:
            return _published(note)
        except StaleVersionError:
            # Read outside the lock; a version landing meanwhile is caught by
            # the next edit's check.
            note.refresh_from_db(fields=["latest_version"])
            return Response(
                {
                    "detail": f"draft {note.id} changed since version {expected}; "
                    "nothing was saved. `current` is the draft as it is now: "
                    "re-apply your edits to its block indices and version_id",
                    "current": {**self.block_service.read(note), **_state(note)},
                },
                status=status.HTTP_409_CONFLICT,
            )
        except (InvalidBlockEditsError, ValueError) as exc:
            return _error(str(exc))
        return Response(
            {
                "note_id": note.id,
                "version_id": version.id,
                "block_count": block_count,
                **_state(note),
            }
        )

    @action(detail=True, methods=["get"])
    def grant_settings(self, request, pk=None):
        note = self.get_object()
        if refusal := _type_refusal(note, RFP):
            return refusal
        details = read_grant_details(note, request.user)
        return Response({**details, **_state(note)})

    @grant_settings.mapping.patch
    def patch_grant_settings(self, request, pk=None):
        note = self.get_object()
        if refusal := _type_refusal(note, RFP) or _edit_refusal(note, request.user):
            return refusal
        try:
            details = update_grant_details(note, request.user, request.data)
        except DetailsPublishedError:
            return _published(note)
        except DraftDetailsError as exc:
            return _error(str(exc))
        return Response({**details, **_state(note)})

    @action(detail=True, methods=["get"])
    def proposal_settings(self, request, pk=None):
        note = self.get_object()
        if refusal := _type_refusal(note, PROPOSAL):
            return refusal
        return Response({**read_proposal_details(note), **_state(note)})

    @proposal_settings.mapping.patch
    def patch_proposal_settings(self, request, pk=None):
        note = self.get_object()
        refusal = _type_refusal(note, PROPOSAL) or _edit_refusal(note, request.user)
        if refusal:
            return refusal
        try:
            details = update_proposal_details(note, request.user, request.data)
        except ProposalPublishedError:
            return _published(note)
        except ProposalDetailsError as exc:
            return _error(str(exc))
        return Response({**details, **_state(note)})


def _validated(serializer_class, data, context=None) -> dict:
    serializer = serializer_class(data=data, context=context or {})
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


def _state(note: Note) -> dict:
    return {
        "published": is_published(note),
        "url": draft_url(note),
        "rfp": live_rfp(note),
    }


def _error(message: str, status_code=status.HTTP_400_BAD_REQUEST) -> Response:
    return Response({"detail": message}, status=status_code)


def _edit_refusal(note: Note, user) -> Response | None:
    """The response refusing ``user``'s change to ``note``, or None if allowed."""
    permissions = note.permissions
    if not (permissions.has_admin_user(user) or permissions.has_editor_user(user)):
        return _error(
            f"no edit permission on draft {note.id}", status.HTTP_403_FORBIDDEN
        )
    return None


_DRAFT_NAMES = {
    RFP: ("an RFP draft", "RFP"),
    PROPOSAL: ("a proposal draft", "proposal"),
}


def _type_refusal(note: Note, expected: str) -> Response | None:
    """The response refusing one type's details for a draft of another type."""
    actual = draft_type(note)
    if actual == expected:
        return None
    return _error(
        f"draft {note.id} is {_DRAFT_NAMES[actual][0]}, "
        f"which has no {_DRAFT_NAMES[expected][1]} details"
    )


def _published(note: Note) -> Response:
    return _error(
        f"draft {note.id} is published and can no longer be changed",
        status.HTTP_409_CONFLICT,
    )
