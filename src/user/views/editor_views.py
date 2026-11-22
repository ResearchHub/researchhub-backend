from django.contrib.contenttypes.models import ContentType
from django.core.paginator import EmptyPage, PageNotAnInteger, Paginator
from django.db.models import Count
from django.db.models.query_utils import Q
from django.utils.dateparse import parse_datetime
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from hub.models import Hub
from hub.permissions import IsModerator
from reputation.models import Contribution
from researchhub_access_group.constants import (
    ASSISTANT_EDITOR,
    ASSOCIATE_EDITOR,
    SENIOR_EDITOR,
)
from user.related_models.user_model import User
from user.serializers import EditorContributionSerializer


def resolve_timeframe_for_contribution(start_date, end_date, query_key=None):

    date_frame = {}

    if start_date:
        date_frame[
            (
                "contributions__created_date__gte"
                if query_key is None
                else query_key + "__gte"
            )
        ] = start_date

    if end_date:
        date_frame[
            (
                "contributions__created_date__lte"
                if query_key is None
                else query_key + "__lte"
            )
        ] = end_date

    return date_frame


MAX_ACTIVE_CONTRIBUTOR_USER_IDS = 50


@api_view(http_method_names=["GET"])
@permission_classes([IsModerator])
def get_hub_active_contributors(request):
    try:
        user_ids = [
            int(user_id)
            for user_id in request.GET.get("userIds", "").split(",")
            if user_id.strip()
        ]
    except ValueError:
        return Response({"detail": "userIds must be integers."}, status=400)
    if len(user_ids) > MAX_ACTIVE_CONTRIBUTOR_USER_IDS:
        return Response(
            {
                "detail": f"At most {MAX_ACTIVE_CONTRIBUTOR_USER_IDS} userIds "
                "are allowed."
            },
            status=400,
        )
    start_date = request.GET.get("startDate", None)
    end_date = request.GET.get("endDate", None)

    if start_date is None or end_date is None:
        return Response(status=400)

    start_date_string = start_date[:-6]
    end_date_string = end_date[:-6]
    end_date = parse_datetime(end_date_string)
    start_date = parse_datetime(start_date_string)

    current_active_contributors = {}
    previous_active_contributors = {}
    for user_id in user_ids:
        user = User.objects.filter(id=user_id).first()
        if user is None:
            continue

        hub_content_type = ContentType.objects.get_for_model(Hub)
        target_permissions = user.permissions.filter(
            access_type__in=[ASSISTANT_EDITOR, ASSOCIATE_EDITOR, SENIOR_EDITOR],
            content_type=hub_content_type,
        )
        target_hub_ids = [permission.object_id for permission in target_permissions]

        total_active_contributors = (
            Contribution.objects.filter(
                contribution_type__in=[
                    Contribution.COMMENTER,
                    Contribution.SUBMITTER,
                    Contribution.SUPPORTER,
                    Contribution.UPVOTER,
                ],
                created_date__gte=start_date,
                created_date__lte=end_date,
                unified_document__hubs__in=target_hub_ids,
            )
            .distinct("user")
            .count()
        )
        current_active_contributors[user_id] = total_active_contributors

        days_between = end_date - start_date

        previous_contributors = (
            Contribution.objects.filter(
                contribution_type__in=[
                    Contribution.COMMENTER,
                    Contribution.SUBMITTER,
                    Contribution.SUPPORTER,
                    Contribution.UPVOTER,
                ],
                created_date__gte=start_date - days_between,
                created_date__lte=end_date - days_between,
                unified_document__hubs__in=target_hub_ids,
            )
            .distinct("user")
            .count()
        )

        previous_active_contributors[user_id] = previous_contributors

    return Response(
        {
            "previous_active_contributors": previous_active_contributors,
            "current_active_contributors": current_active_contributors,
        }
    )


@api_view(http_method_names=["GET"])
@permission_classes([IsModerator])
def get_editors_by_contributions(request):
    editor_qs = User.objects.filter(
        permissions__isnull=False,
        permissions__access_type__in=[
            ASSISTANT_EDITOR,
            ASSOCIATE_EDITOR,
            SENIOR_EDITOR,
        ],
        permissions__content_type=ContentType.objects.get_for_model(Hub),
    ).distinct()

    start_date = request.GET.get("startDate", None)
    end_date = request.GET.get("endDate", None)
    timeframe_query = Q(
        **resolve_timeframe_for_contribution(start_date, end_date),
    )

    # NOTE: We need time_query at contributions level, NOT at editor_qs
    total_contrib_query = (
        Q(
            contributions__contribution_type__in=[
                Contribution.COMMENTER,
                Contribution.SUBMITTER,
                Contribution.SUPPORTER,
            ],
        )
        & timeframe_query
    )

    qs_key = "contributions__contribution_type"
    comment_query = Q(**{qs_key: Contribution.COMMENTER}) & timeframe_query

    submission_query = Q(**{qs_key: Contribution.SUBMITTER}) & timeframe_query

    support_query = Q(**{qs_key: Contribution.SUPPORTER}) & timeframe_query

    hub_id = request.GET.get("hub_id", None)
    if hub_id is not None:
        contribution_hub_query = Q(contributions__unified_document__hubs__in=[hub_id])
        editor_qs = editor_qs.filter(permissions__object_id=hub_id)
        total_contrib_query = total_contrib_query & contribution_hub_query
        comment_query = comment_query & contribution_hub_query
        submission_query = submission_query & contribution_hub_query
        support_query = support_query & contribution_hub_query

    editor_qs = editor_qs.prefetch_related(
        "contributions",
        "contributions__unified_document__hubs",
        "contributions__created_date__gte",
    )

    order_by = (
        "-total_contribution_count"
        if request.GET.get("order_by", "desc") == "desc"
        else "total_contribution_count"
    )

    editor_qs_ranked_by_contribution = editor_qs.annotate(
        total_contribution_count=Count("id", filter=total_contrib_query),
        comment_count=Count("id", filter=comment_query),
        submission_count=Count("id", filter=submission_query),
        support_count=Count("id", filter=support_query),
    ).order_by(order_by)

    paginator = Paginator(
        editor_qs_ranked_by_contribution,  # qs
        10,  # page size
    )
    curr_page_number = request.GET.get("page") or 1
    try:
        curr_pagation = paginator.page(curr_page_number)
    except EmptyPage, PageNotAnInteger:
        return Response({"detail": "Invalid page."}, status=404)

    return Response(
        {
            "count": paginator.count,
            "has_more": curr_pagation.has_next(),
            "page": curr_page_number,
            "result": EditorContributionSerializer(
                curr_pagation.object_list,
                many=True,
                context={"target_hub_id": hub_id},
            ).data,
        },
        status=200,
    )
