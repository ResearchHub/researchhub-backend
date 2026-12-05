"""Scientist Finder accounts and hand grants, for moderators and hub editors.

``recruiting/admin/accounts/?q=&page=`` lists the accounts;
``recruiting/admin/grants/`` grants a pass to ``user_id`` or ``email`` (an
email without an account leaves an invite); ``recruiting/admin/accounts/<id>/
revoke/`` ends an account's hand grants; ``recruiting/admin/invites/`` lists
unclaimed invites and ``recruiting/admin/invites/<id>/`` withdraws one.
"""

from django.contrib.auth import get_user_model
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from research_ai.permissions import IsModeratorOrHubEditor
from research_ai.services.recruiting_chat.admin_service import (
    MAX_GRANT_DAYS,
    AmbiguousEmailError,
    RecruitingAdminService,
)

ADMIN_PERMISSIONS = [IsAuthenticated, IsModeratorOrHubEditor]


class GrantSerializer(serializers.Serializer):
    user_id = serializers.IntegerField(required=False)
    email = serializers.EmailField(required=False)
    days = serializers.IntegerField(min_value=1, max_value=MAX_GRANT_DAYS)

    def validate(self, attrs):
        if bool(attrs.get("user_id")) == bool(attrs.get("email")):
            raise serializers.ValidationError("Give either user_id or email.")
        return attrs


class RecruitingAdminAccountsView(APIView):
    permission_classes = ADMIN_PERMISSIONS
    service_class = RecruitingAdminService

    def get(self, request):
        try:
            page = int(request.query_params.get("page", 1))
        except ValueError:
            page = 1
        return Response(
            self.service_class().accounts(
                query=request.query_params.get("q", ""), page=page
            )
        )


class RecruitingAdminGrantView(APIView):
    permission_classes = ADMIN_PERMISSIONS
    service_class = RecruitingAdminService

    def post(self, request):
        serializer = GrantSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        service = self.service_class()
        user = None
        if data.get("user_id"):
            user = get_object_or_404(get_user_model(), pk=data["user_id"])
        try:
            result = service.grant(
                days=data["days"],
                by=request.user,
                user=user,
                email=data.get("email", ""),
            )
        except AmbiguousEmailError as error:
            return Response(
                {
                    "detail": "Several accounts have this email; grant by account.",
                    "user_ids": error.user_ids,
                },
                status=status.HTTP_409_CONFLICT,
            )
        if result.invite is not None:
            return Response(
                {"granted": "invite", "invite": service.invite_row(result.invite)},
                status=status.HTTP_201_CREATED,
            )
        return Response(
            {
                "granted": "pass",
                "account": service.account(result.recruiting_pass.user),
            },
            status=status.HTTP_201_CREATED,
        )


class RecruitingAdminRevokeView(APIView):
    permission_classes = ADMIN_PERMISSIONS
    service_class = RecruitingAdminService

    def post(self, request, user_id):
        user = get_object_or_404(get_user_model(), pk=user_id)
        service = self.service_class()
        revoked = service.revoke(user)
        return Response({"revoked": revoked, "account": service.account(user)})


class RecruitingAdminInvitesView(APIView):
    permission_classes = ADMIN_PERMISSIONS
    service_class = RecruitingAdminService

    def get(self, request):
        service = self.service_class()
        return Response({"results": [service.invite_row(i) for i in service.invites()]})


class RecruitingAdminInviteDetailView(APIView):
    permission_classes = ADMIN_PERMISSIONS
    service_class = RecruitingAdminService

    def delete(self, request, invite_id):
        if not self.service_class().withdraw_invite(invite_id):
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(status=status.HTTP_204_NO_CONTENT)
