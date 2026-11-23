from django.core.cache import cache
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import (
    AllowAny,
    IsAuthenticatedOrReadOnly,
)
from rest_framework.response import Response

from hub.mappers.arxiv_mappings import ARXIV_MAPPINGS
from hub.mappers.biorxiv_mappings import BIORXIV_MAPPINGS
from hub.mappers.chemrxiv_mappings import CHEMRXIV_MAPPINGS
from hub.mappers.medrxiv_mappings import MEDRXIV_MAPPINGS
from paper.utils import get_cache_key
from user.models import User
from user.views.follow_view_mixins import FollowViewActionMixin

from .filters import HubFilter
from .models import Hub
from .permissions import CanManageEditors
from .serializers import CreateEditorSerializer, DeleteEditorSerializer, HubSerializer
from .services.hub_editor_service import HubEditorService


class CustomPageLimitPagination(PageNumberPagination):
    page_size_query_param = "page_limit"
    max_page_size = 100
    page_size = 40


class HubViewSet(viewsets.ReadOnlyModelViewSet, FollowViewActionMixin):
    queryset = Hub.objects.filter(is_removed=False)
    serializer_class = HubSerializer
    filter_backends = (
        SearchFilter,
        DjangoFilterBackend,
        OrderingFilter,
    )
    permission_classes = [IsAuthenticatedOrReadOnly]
    pagination_class = CustomPageLimitPagination
    filterset_class = HubFilter
    search_fields = "name"

    def get_queryset(self):
        queryset = super().get_queryset()
        exclude_journals = (
            self.request.query_params.get("exclude_journals", "").lower() == "true"
        )
        if exclude_journals:
            queryset = queryset.exclude(namespace="journal")
        return queryset

    def get_serializer_context(self):
        return {
            **super().get_serializer_context(),
            "rag_dps_get_user": {
                "_include_fields": [
                    "author_profile",
                    "id",
                ]
            },
            "hub_shs_get_editor_permission_groups": {"_exclude_fields": ("source",)},
        }

    def list(self, request):
        page = request.query_params.get("page", 1)
        ordering = request.query_params.get("ordering", None)

        # only cache the first page of trending hubs,
        # since it's the most frequently queried
        if ordering == "-paper_count,-discussion_count,id" and page == 1:
            cache_key = get_cache_key("hubs", "trending_v2")
            cache_hit = cache.get(cache_key)

            if cache_hit:
                return Response(cache_hit)
            else:
                response = super().list(request)
                data = response.data
                cache.set(cache_key, data, timeout=60 * 60 * 24 * 7)
                return Response(data)
        else:
            return super().list(request)

    @action(
        detail=False,
        methods=["POST"],
        permission_classes=[CanManageEditors],
    )
    def create_new_editor(self, request, pk=None):
        serializer = CreateEditorSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        target_user = self._get_editor_target(data["editor_email"])
        if target_user.is_suspended:
            return Response(
                {"detail": "Suspended users cannot be made editors."}, status=400
            )

        hub = Hub.objects.get(id=data["selected_hub_id"])
        HubEditorService().grant(request.user, target_user, hub, data["editor_type"])
        return Response("OK", status=200)

    @action(
        detail=False,
        methods=["POST"],
        permission_classes=[CanManageEditors],
    )
    def delete_editor(self, request, pk=None):
        serializer = DeleteEditorSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        target_user = self._get_editor_target(data["editor_email"])
        HubEditorService().revoke(request.user, target_user, data["selected_hub_id"])
        return Response("OK", status=200)

    def _get_editor_target(self, email):
        matches = list(User.objects.filter(email__iexact=email)[:2])
        if len(matches) != 1:
            # Also covers the rare case of two accounts whose emails differ
            # only by case: refuse rather than guess.
            raise NotFound("User not found.")
        return matches[0]

    @action(detail=False, methods=["GET"], permission_classes=[AllowAny])
    def primary_only(self, request):
        """
        Returns a list of all unique hubs (both categories and subcategories)
        that appear in the mappings, deduplicated, sorted by paper_count descending.
        """

        cache_key = get_cache_key("hubs", "primary_only_v2")
        cached_data = cache.get(cache_key)

        if cached_data:
            return Response(cached_data, status=200)

        # Extract all unique hub slugs (both category and subcategory) from mappings
        all_hub_slugs = set()
        all_mappings = [
            ARXIV_MAPPINGS,
            BIORXIV_MAPPINGS,
            CHEMRXIV_MAPPINGS,
            MEDRXIV_MAPPINGS,
        ]

        for source in all_mappings:
            for category_slug, subcategory_slug in source.values():
                if category_slug:
                    all_hub_slugs.add(category_slug)
                if subcategory_slug:
                    all_hub_slugs.add(subcategory_slug)

        # Get all unique hubs, sorted by paper_count descending
        primary_hubs = Hub.objects.filter(
            slug__in=all_hub_slugs, is_removed=False
        ).order_by("-paper_count")

        # Serialize all results
        serializer = self.get_serializer(primary_hubs, many=True)

        # Return with count and results format
        response_data = {"count": primary_hubs.count(), "results": serializer.data}

        cache.set(cache_key, response_data, timeout=60 * 60 * 24)

        return Response(response_data, status=200)
