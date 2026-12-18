import csv
import logging

from django.contrib.contenttypes.models import ContentType
from django.http import HttpResponse
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from analytics.amplitude import track_event
from purchase.models import FundingPool
from purchase.related_models.constants.currency import USD
from purchase.serializers.funding_pool_serializer import (
    FUNDING_POOL_DETAIL_FIELDS,
    DynamicFundingPoolSerializer,
    FundingPoolContributionSerializer,
    FundingPoolDistributeDafSerializer,
    FundingPoolDistributeSerializer,
)
from purchase.services.funding_pool_refund_service import (
    DAF_REFUND_CSV_HEADERS,
    FundingPoolRefundService,
)
from purchase.services.funding_pool_service import FundingPoolService
from researchhub_document.related_models.researchhub_post_model import ResearchhubPost
from user.permissions import IsModerator
from user.related_models.follow_model import Follow

logger = logging.getLogger(__name__)


class FundingPoolViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = FundingPool.objects.all()
    serializer_class = DynamicFundingPoolSerializer
    permission_classes = [IsAuthenticated]
    http_method_names = ["get", "head", "options", "post"]

    def dispatch(self, request, *args, **kwargs):
        self.funding_pool_service = kwargs.pop(
            "funding_pool_service", FundingPoolService()
        )
        self.funding_pool_refund_service = kwargs.pop(
            "funding_pool_refund_service", FundingPoolRefundService()
        )
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        visible_doc_ids = ResearchhubPost.objects.visible_to(self.request.user).values(
            "unified_document_id"
        )
        return (
            super()
            .get_queryset()
            .filter(grant__unified_document_id__in=visible_doc_ids)
            .select_related("grant")
            .with_daf_totals()
        )

    def get_serializer(self, *args, **kwargs):
        # Every action but `list` returns one pool, so it can afford the
        # contributors summary; `list` keeps the serializer's lighter default.
        if self.action != "list":
            kwargs.setdefault("_include_fields", FUNDING_POOL_DETAIL_FIELDS)
        return super().get_serializer(*args, **kwargs)

    def get_serializer_context(self):
        context = super().get_serializer_context()
        user_summary_fields = {
            "_include_fields": (
                "id",
                "author_profile",
                "first_name",
                "last_name",
            )
        }
        context["pch_dfps_get_created_by"] = user_summary_fields
        context["pch_dfps_get_contributors"] = user_summary_fields
        context["usr_dus_get_author_profile"] = {
            "_include_fields": (
                "id",
                "first_name",
                "last_name",
                "created_date",
                "updated_date",
                "profile_image",
                "is_verified",
            )
        }
        return context

    @staticmethod
    def _can_distribute(user, pool) -> bool:
        """Only the RFP creator or a moderator moves pool money to proposals."""
        return user == pool.grant.created_by or bool(user.moderator)

    def _get_pool_or_error(self, pk):
        try:
            return self.get_queryset().get(id=pk), None
        except FundingPool.DoesNotExist:
            return None, Response(
                {"message": "Funding pool does not exist"}, status=400
            )

    @track_event
    @action(
        methods=["POST"],
        detail=True,
        permission_classes=[IsAuthenticated],
    )
    def create_contribution(self, request, *args, **kwargs):
        input_serializer = FundingPoolContributionSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        validated = input_serializer.validated_data

        pool, error_response = self._get_pool_or_error(kwargs.get("pk"))
        if error_response:
            return error_response

        currency = validated["amount_currency"]
        try:
            contribution = self.funding_pool_service.create_contribution(
                user=request.user,
                pool=pool,
                amount=validated["amount"],
                currency=currency,
                use_credits=validated["use_credits"],
                origin_fund_id=validated.get("origin_fund_id") or None,
            )
        except ValueError as error:
            return Response({"message": str(error)}, status=400)

        # Let the contributor follow the grant document when present
        grant = pool.grant
        document = grant.unified_document.get_document()
        if document is not None:
            Follow.objects.get_or_create(
                user=request.user,
                object_id=document.id,
                content_type=ContentType.objects.get_for_model(document),
            )

        pool.refresh_from_db()
        context = self.get_serializer_context()
        serializer = self.get_serializer(pool, context=context)
        response = Response(serializer.data)
        if currency == USD:
            response.amplitude_data = {
                "usd_contribution_id": contribution.id,
                "amount_currency": currency,
            }
        else:
            response.amplitude_data = {
                "purchase_id": contribution.id,
                "amount_currency": currency,
            }
        return response

    @track_event
    @action(
        methods=["POST"],
        detail=True,
        permission_classes=[IsAuthenticated],
    )
    def distribute(self, request, *args, **kwargs):
        input_serializer = FundingPoolDistributeSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        validated = input_serializer.validated_data

        pool, error_response = self._get_pool_or_error(kwargs.get("pk"))
        if error_response:
            return error_response

        if not self._can_distribute(request.user, pool):
            return Response({"message": "Permission denied"}, status=403)

        try:
            self.funding_pool_service.distribute(
                pool=pool,
                distributed_by=request.user,
                amount=validated["amount"],
                application_id=validated["application_id"],
            )
        except ValueError as error:
            return Response({"message": str(error)}, status=400)

        pool.refresh_from_db()
        context = self.get_serializer_context()
        serializer = self.get_serializer(pool, context=context)
        return Response(serializer.data)

    @track_event
    @action(
        methods=["POST"],
        detail=True,
        permission_classes=[IsAuthenticated],
    )
    def distribute_daf(self, request, *args, **kwargs):
        input_serializer = FundingPoolDistributeDafSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        validated = input_serializer.validated_data

        pool, error_response = self._get_pool_or_error(kwargs.get("pk"))
        if error_response:
            return error_response

        if not self._can_distribute(request.user, pool):
            return Response({"message": "Permission denied"}, status=403)

        try:
            self.funding_pool_service.distribute_daf(
                pool=pool,
                distributed_by=request.user,
                amount_cents=validated["amount_cents"],
                application_id=validated["application_id"],
            )
        except ValueError as error:
            return Response({"message": str(error)}, status=400)

        pool.refresh_from_db()
        context = self.get_serializer_context()
        serializer = self.get_serializer(pool, context=context)
        return Response(serializer.data)

    @action(
        methods=["GET"],
        detail=True,
        permission_classes=[IsModerator],
    )
    def refund_preview(self, request, *args, **kwargs):
        """What a refund would return to each contributor. Changes nothing."""
        pool, error_response = self._get_pool_or_error(kwargs.get("pk"))
        if error_response:
            return error_response

        try:
            preview = self.funding_pool_refund_service.preview(pool)
        except ValueError as error:
            return Response({"message": str(error)}, status=400)
        return Response(preview)

    @track_event
    @action(
        methods=["POST"],
        detail=True,
        permission_classes=[IsModerator],
    )
    def refund(self, request, *args, **kwargs):
        """
        Close the pool and return its unallocated money to contributors.
        Takes no input: amounts and recipients come from the pool's records.
        """
        pool, error_response = self._get_pool_or_error(kwargs.get("pk"))
        if error_response:
            return error_response

        try:
            self.funding_pool_refund_service.refund(pool, refunded_by=request.user)
        except ValueError as error:
            return Response({"message": str(error)}, status=400)
        except RuntimeError:
            logger.exception("Funding pool %s refund failed", pool.id)
            return Response({"message": "Failed to refund funding pool"}, status=500)

        pool = self.get_queryset().get(id=pool.id)
        context = self.get_serializer_context()
        serializer = self.get_serializer(pool, context=context)
        return Response(serializer.data)

    @action(
        methods=["GET"],
        detail=True,
        permission_classes=[IsModerator],
        url_path="daf_refunds.csv",
    )
    def daf_refunds_csv(self, request, *args, **kwargs):
        """CSV of refunded DAF gifts, for staff to return through Endaoment."""
        pool, error_response = self._get_pool_or_error(kwargs.get("pk"))
        if error_response:
            return error_response

        rows = self.funding_pool_refund_service.export_daf_refunds(pool)

        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = (
            f'attachment; filename="funding_pool_{pool.id}_daf_refunds.csv"'
        )
        writer = csv.writer(response)
        writer.writerow(DAF_REFUND_CSV_HEADERS)
        writer.writerows(rows)
        return response
