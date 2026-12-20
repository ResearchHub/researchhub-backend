from django.core.cache import cache
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import (
    AllowAny,
    IsAuthenticated,
    IsAuthenticatedOrReadOnly,
)
from rest_framework.response import Response

from paper.related_models.authorship_model import Authorship
from researchhub_document.related_models.researchhub_unified_document_model import (
    ResearchhubUnifiedDocument,
)
from researchhub_document.serializers.researchhub_unified_document_serializer import (
    DynamicUnifiedDocumentSerializer,
)
from researchhub_document.views.researchhub_unified_document_views import (
    ResearchhubUnifiedDocumentViewSet,
)
from user.models import Author
from user.permissions import DeleteAuthorPermission, IsVerifiedUser, UpdateAuthor
from user.serializers import AuthorEditableSerializer, AuthorSerializer
from user.services.author_profile_summary_service import AuthorProfileSummaryService
from user.services.profile_deletion_service import ProfileDeletionService
from user.tasks import invalidate_author_profile_caches
from user.views.follow_view_mixins import FollowViewActionMixin
from utils.permissions import CreateOrUpdateIfAllowed

PROFILE_SUMMARY_CACHE_TIMEOUT = 60 * 10


class FundingGivenPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class AuthorViewSet(viewsets.ModelViewSet, FollowViewActionMixin):
    queryset = Author.objects.select_related(
        "user",
        "user__userverification",
    )
    serializer_class = AuthorSerializer
    filter_backends = (SearchFilter, OrderingFilter)
    search_fields = ("first_name", "last_name")
    permission_classes = [
        (IsAuthenticatedOrReadOnly & UpdateAuthor & CreateOrUpdateIfAllowed)
        | DeleteAuthorPermission
    ]

    def perform_destroy(self, instance):
        ProfileDeletionService().delete_author(instance)

    @staticmethod
    def _is_own_profile(request, author: Author) -> bool:
        return author.user_id is not None and author.user_id == request.user.id

    def create(self, request, *args, **kwargs):
        """Override to use an editable serializer."""
        serializer = AuthorEditableSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(
            serializer.data, status=status.HTTP_201_CREATED, headers=headers
        )

    def update(self, request, *args, **kwargs):
        """Override to use an editable serializer."""
        partial = kwargs.pop("partial", False)
        instance = self.get_object()
        serializer = AuthorEditableSerializer(
            instance, data=request.data, partial=partial
        )
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)

        if getattr(instance, "_prefetched_objects_cache", None):
            # If 'prefetch_related' has been applied to a queryset, we need to
            # forcibly invalidate the prefetch cache on the instance.
            instance._prefetched_objects_cache = {}

        return Response(serializer.data)

    @action(
        detail=True,
        methods=["get"],
    )
    def publications(self, request, pk=None):
        author = self.get_object()

        # Get documents from cache if available
        cache_key = f"author-{author.id}-publications"
        documents = cache.get(cache_key)

        if not documents:
            # Use UNION for better query performance (avoids sequential scan)
            direct = Authorship.objects.filter(author=author)
            merged = Authorship.objects.filter(author__merged_with_author=author)
            all_authorships = direct.union(merged)

            # Get doc IDs and sort by citations (UNION doesn't support order_by)
            authorship_ids = list(all_authorships.values_list("id", flat=True))
            authored_doc_ids = list(
                Authorship.objects.filter(id__in=authorship_ids)
                .order_by("-paper__citations")
                .values_list("paper__unified_document_id", flat=True)
            )

            docs = ResearchhubUnifiedDocument.objects.filter(id__in=authored_doc_ids)

            # Maintain the ordering authored papers
            documents = sorted(docs, key=lambda x: authored_doc_ids.index(x.id))

            cache.set(cache_key, documents, timeout=60 * 60 * 24)

        context = ResearchhubUnifiedDocumentViewSet._get_serializer_context(self)
        page = self.paginate_queryset(documents)

        serializer = DynamicUnifiedDocumentSerializer(
            page,
            _include_fields=[
                "id",
                "created_date",
                "documents",
                "document_filter",
                "document_type",
                "hubs",
                "reviews",
                "score",
                "fundraise",
                "grant",
            ],
            many=True,
            context=context,
        )

        serializer_data = serializer.data

        return self.get_paginated_response(serializer_data)

    @action(
        detail=True,
        permission_classes=[IsAuthenticated, IsVerifiedUser],
    )
    @publications.mapping.delete
    def delete_publications(self, request, pk=None):
        paper_ids = request.data.get("paper_ids", [])

        authorships = Authorship.objects.filter(
            paper__id__in=paper_ids, author=request.user.author_profile
        )

        count, _ = authorships.delete()
        invalidate_author_profile_caches(None, request.user.author_profile.id)
        return Response({"count": count}, status=status.HTTP_200_OK)

    @action(detail=True, methods=["get"], permission_classes=[AllowAny])
    def minimal_overview(self, request, pk=None):
        author = self.get_object()
        context = {
            "usr_dus_get_author_profile": {
                "_include_fields": (
                    "id",
                    "first_name",
                    "last_name",
                    "university",
                    "facebook",
                    "linkedin",
                    "twitter",
                    "google_scholar",
                    "description",
                    "education",
                    "headline",
                    "profile_image",
                    "is_orcid_connected",
                    "is_x_connected",
                )
            }
        }
        serializer = AuthorSerializer(
            author,
            context=context,
        )
        return Response(serializer.data, status=200)

    @action(detail=True, methods=["get"], permission_classes=[AllowAny])
    def profile_summary(self, request, pk=None):
        """Public counts and funding totals for the author's profile header.

        The figures are the same for every viewer and are cached per author.
        The author's own user always gets fresh figures, which also refresh
        the cache, so someone who just gave or published sees it on their
        profile straight away.

        When the author keeps what they gave private, other viewers get
        ``given``, ``funded_count`` and ``gifts_count`` as null. The setting
        is read on every request, so changing it takes effect at once.
        """
        author = self.get_object()

        cache_key = f"author-{author.id}-profile-summary"
        is_own_profile = self._is_own_profile(request, author)
        summary = None if is_own_profile else cache.get(cache_key)
        if summary is None:
            summary = AuthorProfileSummaryService().get_summary(author)
            cache.set(cache_key, summary, timeout=PROFILE_SUMMARY_CACHE_TIMEOUT)

        if not (author.is_funding_given_public or is_own_profile):
            summary = AuthorProfileSummaryService.hide_funding_given(summary)

        return Response(
            {**summary, "is_funding_given_public": author.is_funding_given_public},
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["get"], permission_classes=[AllowAny])
    def funding_given(self, request, pk=None):
        """The proposals and RFPs the author gave to, one row per work.

        Rows are largest first and add up to the profile summary's ``given``.
        Like ``profile_summary``, the list is the same for every viewer, is
        cached per author, and is always fresh for the author themself. Only
        the author may read it when they keep what they gave private.
        """
        author = self.get_object()

        is_own_profile = self._is_own_profile(request, author)
        if not (author.is_funding_given_public or is_own_profile):
            raise PermissionDenied("This person keeps what they gave private.")

        cache_key = f"author-{author.id}-funding-given"
        rows = None if is_own_profile else cache.get(cache_key)
        if rows is None:
            rows = AuthorProfileSummaryService().get_funding_given(author)
            cache.set(cache_key, rows, timeout=PROFILE_SUMMARY_CACHE_TIMEOUT)

        paginator = FundingGivenPagination()
        page = paginator.paginate_queryset(rows, request, view=self)
        return paginator.get_paginated_response(page)
