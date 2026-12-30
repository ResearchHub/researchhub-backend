"""Prospect signals, for moderators: people on X who say they want research
done.

``prospects/people/`` lists the people with leads matching the filters
(``signal``, ``status``, ``source``, ``q``, ``sort``, ``page``), each with
those leads, and ``prospects/people/<handle>/`` sets the status of all of a
person's leads; ``prospects/leads/`` lists leads one by one with the same
filters and ``prospects/leads/<id>/`` sets one's status;
``prospects/watchlist/`` lists the accounts every run reads and adds a list
of handles to them, and ``prospects/watchlist/<id>/`` removes one;
``prospects/runs/`` shows the run running and the last one finished, and
starts a run.
"""

from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from research_ai.models import ProspectLead, ProspectRun, ProspectWatchlistAccount
from research_ai.services.prospect_signals.prospect_service import (
    MAX_HANDLES_PER_ADD,
    SORTS,
    ProspectService,
)
from research_ai.services.prospect_signals.run_service import ProspectRunService
from user.permissions import IsModerator

PERMISSIONS = [IsAuthenticated, IsModerator]


class LeadSerializer(serializers.ModelSerializer):
    author = serializers.SerializerMethodField()

    class Meta:
        model = ProspectLead
        fields = [
            "id",
            "post_id",
            "url",
            "text",
            "context",
            "posted_at",
            "found_at",
            "likes",
            "source",
            "signal",
            "confidence",
            "research_area",
            "summary",
            "evidence_quote",
            "author_kind",
            "score",
            "status",
            "author",
        ]

    def get_author(self, lead: ProspectLead) -> dict:
        return {
            "username": lead.author_username,
            "name": lead.author_name,
            "bio": lead.author_bio,
            "followers": lead.author_followers,
            "verified": lead.author_verified,
            "avatar_url": lead.author_avatar_url,
        }


class AccountSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProspectWatchlistAccount
        fields = [
            "id",
            "handle",
            "name",
            "bio",
            "followers",
            "x_status",
            "kind",
            "source",
            "found_by",
            "why",
            "post_url",
            "added_at",
        ]


class RunSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProspectRun
        fields = [
            "id",
            "status",
            "trigger",
            "include_grok",
            "started_at",
            "finished_at",
            "posts_read",
            "posts_judged",
            "leads_found",
            "wishes_found",
            "accounts_added",
            "grok_cost_usd",
            "error",
        ]


class LeadQuerySerializer(serializers.Serializer):
    signal = serializers.ChoiceField(ProspectLead.Signal.choices, required=False)
    status = serializers.ChoiceField(ProspectLead.Status.choices, required=False)
    source = serializers.ChoiceField(ProspectLead.Source.choices, required=False)
    q = serializers.CharField(required=False, allow_blank=True, max_length=200)
    sort = serializers.ChoiceField(list(SORTS), required=False, default="score")
    page = serializers.IntegerField(required=False, min_value=1, default=1)


class PersonSerializer(serializers.Serializer):
    username = serializers.CharField()
    contacted_at = serializers.DateTimeField(allow_null=True)
    leads = LeadSerializer(many=True)


class LeadStatusSerializer(serializers.Serializer):
    status = serializers.ChoiceField(ProspectLead.Status.choices)


class AddAccountsSerializer(serializers.Serializer):
    handles = serializers.ListField(
        # A pasted list may hold blanks; they are skipped.
        child=serializers.CharField(max_length=64, allow_blank=True),
        allow_empty=False,
        max_length=MAX_HANDLES_PER_ADD,
    )
    note = serializers.CharField(required=False, allow_blank=True, default="")


class ProspectLeadListView(APIView):
    permission_classes = PERMISSIONS
    service_class = ProspectService

    def get(self, request):
        params = LeadQuerySerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        data = params.validated_data
        page = self.service_class().leads(
            signal=data.get("signal", ""),
            status=data.get("status", ""),
            source=data.get("source", ""),
            query=data.get("q", ""),
            sort=data["sort"],
            page=data["page"],
        )
        return Response(
            {
                "count": page.count,
                "page": page.page,
                "page_size": page.page_size,
                "results": LeadSerializer(page.leads, many=True).data,
            }
        )


class ProspectPeopleView(APIView):
    permission_classes = PERMISSIONS
    service_class = ProspectService

    def get(self, request):
        params = LeadQuerySerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        data = params.validated_data
        page = self.service_class().people(
            signal=data.get("signal", ""),
            status=data.get("status", ""),
            source=data.get("source", ""),
            query=data.get("q", ""),
            sort=data["sort"],
            page=data["page"],
        )
        return Response(
            {
                "count": page.count,
                "page": page.page,
                "page_size": page.page_size,
                "results": PersonSerializer(page.people, many=True).data,
            }
        )


class ProspectPersonView(APIView):
    permission_classes = PERMISSIONS
    service_class = ProspectService

    def patch(self, request, username):
        """Set the status of every lead by ``username``: 404 if they have
        none."""
        body = LeadStatusSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        status_ = body.validated_data["status"]
        if not self.service_class().set_person_status(username, status_, request.user):
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response({"username": username, "status": status_})


class ProspectLeadDetailView(APIView):
    permission_classes = PERMISSIONS
    service_class = ProspectService

    def patch(self, request, lead_id):
        lead = get_object_or_404(ProspectLead, id=lead_id)
        body = LeadStatusSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        lead = self.service_class().set_lead_status(
            lead, body.validated_data["status"], request.user
        )
        return Response(LeadSerializer(lead).data)


class ProspectWatchlistView(APIView):
    permission_classes = PERMISSIONS
    service_class = ProspectService

    def get(self, request):
        accounts = self.service_class().watchlist()
        return Response({"results": AccountSerializer(accounts, many=True).data})

    def post(self, request):
        """Add ``handles`` (with or without @). 200 with the accounts
        ``added``, the handles ``already_listed`` and the ``invalid`` entries:
        one bad handle does not stop the rest."""
        body = AddAccountsSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        result = self.service_class().add_accounts(
            body.validated_data["handles"],
            body.validated_data["note"],
            request.user,
        )
        return Response(
            {
                "added": AccountSerializer(result.added, many=True).data,
                "already_listed": result.already_listed,
                "invalid": result.invalid,
            }
        )


class ProspectWatchlistAccountView(APIView):
    permission_classes = PERMISSIONS
    service_class = ProspectService

    def delete(self, request, account_id):
        if not self.service_class().remove_account(account_id):
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(status=status.HTTP_204_NO_CONTENT)


class ProspectRunsView(APIView):
    permission_classes = PERMISSIONS
    service_class = ProspectRunService

    def get(self, request):
        running, last_finished = self.service_class().current()
        return Response(
            {
                "running": RunSerializer(running).data if running else None,
                "last_finished": (
                    RunSerializer(last_finished).data if last_finished else None
                ),
            }
        )

    def post(self, request):
        run = self.service_class().start_manual(request.user)
        return Response(
            {"run": RunSerializer(run).data}, status=status.HTTP_202_ACCEPTED
        )
