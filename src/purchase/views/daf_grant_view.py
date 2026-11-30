from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponseBase
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import mixins, viewsets
from rest_framework.decorators import action
from rest_framework.request import Request
from rest_framework.response import Response

from purchase.models import DafGrant
from purchase.serializers.daf_grant_serializer import (
    DafGrantDonorSerializer,
    DafGrantSerializer,
    ModeratorDafGrantSerializer,
)
from purchase.services.daf_grant_service import DafGrantService
from user.permissions import IsModerator


class DafGrantViewSet(
    mixins.CreateModelMixin, mixins.ListModelMixin, viewsets.GenericViewSet
):
    serializer_class = DafGrantSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ["fundraise", "funding_pool", "status", "reference_code"]
    staff_actions = ("pending", "receive")

    def dispatch(self, request: HttpRequest, *args, **kwargs) -> HttpResponseBase:
        """Attach the grant service, letting tests pass their own."""
        self.daf_grant_service = kwargs.pop("daf_grant_service", DafGrantService())
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self) -> QuerySet[DafGrant]:
        """Scope donors to their own grants; staff reach every grant to match."""
        if self.action in self.staff_actions:
            return DafGrant.objects.select_related(
                "user",
                "fundraise__unified_document",
                "funding_pool__grant__unified_document",
            )
        return DafGrant.objects.filter(user=self.request.user)

    def get_serializer_class(self) -> type[DafGrantSerializer]:
        """Show staff who sent each grant and which proposal it funds."""
        if self.action in self.staff_actions:
            return ModeratorDafGrantSerializer
        return super().get_serializer_class()

    def perform_create(self, serializer: DafGrantSerializer) -> None:
        """Open the grant through the service so its rules apply."""
        serializer.instance = self.daf_grant_service.start_grant(
            user=self.request.user, **serializer.validated_data
        )

    @action(detail=True, methods=["post"])
    def confirm(self, request: Request, pk: str | None = None) -> Response:
        """Mark that the donor recommended the grant at their sponsor."""
        donor = DafGrantDonorSerializer(data=request.data)
        donor.is_valid(raise_exception=True)
        grant = self.daf_grant_service.confirm_grant(
            self.get_object(), donor.validated_data
        )
        return Response(self.get_serializer(grant).data)

    @action(detail=True, methods=["post"])
    def cancel(self, request: Request, pk: str | None = None) -> Response:
        """Withdraw a grant the donor did not send."""
        grant = self.daf_grant_service.cancel_grant(self.get_object())
        return Response(self.get_serializer(grant).data)

    @action(detail=False, permission_classes=[IsModerator])
    def pending(self, request: Request) -> Response:
        """List open grants for staff to match, filterable by status or code."""
        grants = self.filter_queryset(
            self.get_queryset().filter(status__in=DafGrant.OPEN_STATUSES)
        )
        page = self.paginate_queryset(grants)
        return self.get_paginated_response(self.get_serializer(page, many=True).data)

    @action(detail=True, methods=["post"], permission_classes=[IsModerator])
    def receive(self, request: Request, pk: str | None = None) -> Response:
        """Record the contribution once Endaoment has received the grant."""
        grant = self.daf_grant_service.receive_grant(self.get_object())
        return Response(self.get_serializer(grant).data)
