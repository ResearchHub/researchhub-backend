from django.shortcuts import get_object_or_404
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from purchase.models import DafGrantPledge, Fundraise
from purchase.serializers.daf_grant_pledge_serializer import (
    DafGrantPledgeCreateSerializer,
    DafGrantPledgeSerializer,
    ModeratorDafGrantPledgeSerializer,
)
from purchase.services.daf_grant_pledge_service import DafGrantPledgeService
from user.permissions import IsModerator


class DafGrantPledgeViewSet(viewsets.GenericViewSet):
    """
    Grants from donor-advised funds outside Endaoment.

    Donors see and change only their own pledges. Pledges never appear in any
    public fundraise data until a moderator marks one received.
    """

    permission_classes = [IsAuthenticated]
    serializer_class = DafGrantPledgeSerializer
    lookup_value_regex = r"\d+"

    def dispatch(self, request, *args, **kwargs):
        self.pledge_service = kwargs.pop("pledge_service", DafGrantPledgeService())
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return DafGrantPledge.objects.filter(user=self.request.user).order_by(
            "-created_date"
        )

    def list(self, request):
        """
        The caller's pledges. `?fundraise_id=` narrows to one fundraise.
        Started pledges (code issued, never confirmed) are left out.
        """
        queryset = self.get_queryset().exclude(status=DafGrantPledge.Status.STARTED)
        fundraise_id = request.query_params.get("fundraise_id")
        if fundraise_id:
            if not fundraise_id.isdigit():
                return Response(
                    {"message": "fundraise_id must be a number"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            queryset = queryset.filter(fundraise_id=fundraise_id)
        return Response(DafGrantPledgeSerializer(queryset, many=True).data)

    def create(self, request):
        """Issue a reference code (or reuse an unconfirmed one) for a grant."""
        serializer = DafGrantPledgeCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        fundraise = get_object_or_404(Fundraise, id=data["fundraise_id"])
        pledge, error = self.pledge_service.start_pledge(
            user=request.user,
            fundraise=fundraise,
            amount_cents=data["amount_cents"],
            provider=data["provider"],
        )
        if error:
            return Response({"message": error}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            DafGrantPledgeSerializer(pledge).data, status=status.HTTP_201_CREATED
        )

    @action(detail=True, methods=["post"])
    def confirm(self, request, pk=None):
        """The donor says they recommended the grant at their provider."""
        pledge = get_object_or_404(self.get_queryset(), pk=pk)
        pledge, error = self.pledge_service.confirm_pledge(request.user, pledge)
        if error:
            return Response({"message": error}, status=status.HTTP_400_BAD_REQUEST)
        return Response(DafGrantPledgeSerializer(pledge).data)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        """The donor withdraws a pledge that hasn't been received."""
        pledge = get_object_or_404(self.get_queryset(), pk=pk)
        pledge, error = self.pledge_service.cancel_pledge(request.user, pledge)
        if error:
            return Response({"message": error}, status=status.HTTP_400_BAD_REQUEST)
        return Response(DafGrantPledgeSerializer(pledge).data)

    @action(
        detail=False,
        methods=["get"],
        url_path="moderation",
        permission_classes=[IsModerator],
    )
    def moderation(self, request):
        """
        All pledges for staff matching incoming grants. Filters: `?status=`
        (defaults to PENDING) and `?reference_code=` (any status).
        """
        queryset = DafGrantPledge.objects.select_related(
            "user", "fundraise__unified_document"
        ).order_by("-created_date")

        reference_code = request.query_params.get("reference_code", "").strip()
        if reference_code:
            queryset = queryset.filter(reference_code__iexact=reference_code)
        else:
            pledge_status = request.query_params.get(
                "status", DafGrantPledge.Status.PENDING
            ).upper()
            if pledge_status not in DafGrantPledge.Status.values:
                return Response(
                    {"message": "Unknown status"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            queryset = queryset.filter(status=pledge_status)

        page = self.paginate_queryset(queryset)
        if page is not None:
            data = ModeratorDafGrantPledgeSerializer(page, many=True).data
            return self.get_paginated_response(data)
        return Response(ModeratorDafGrantPledgeSerializer(queryset, many=True).data)

    @action(
        detail=True,
        methods=["post"],
        url_path="mark_received",
        permission_classes=[IsModerator],
    )
    def mark_received(self, request, pk=None):
        """Staff matched the grant; it now counts toward the fundraise."""
        pledge = get_object_or_404(DafGrantPledge, pk=pk)
        pledge, error = self.pledge_service.mark_received(pledge)
        if error:
            return Response({"message": error}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ModeratorDafGrantPledgeSerializer(pledge).data)
