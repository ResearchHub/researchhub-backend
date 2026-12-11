"""API for Scientist Finder chats.

The chat routes mirror the assistant's under ``recruiting/chats/`` and reuse
its views with the recruiting service; the list routes add reading the list,
removing a person, looking up their email, and exporting it as CSV. Chats are
private to their creator, so another user's chat id is a 404. Access is
``RecruitingChatPermission`` (any account not blocked); budget admission
applies to each message as for the assistant, and to each email lookup, which
also needs an extended account (``RecruitingPassPermission``). ``access/``
reports whether the account may use the tool, and its ``plan``.
``pass/checkout/`` starts subscribing to the Scientist Finder pass, and
``pass/portal/`` opens the billing page where it is managed and cancelled.
``chats/<id>/filters/`` replaces a search's filters (extended accounts only;
the agent may set them for anyone), ``chats/<id>/refill/`` tries again to
refill the list after such a change, ``institutions/?q=`` finds
institutions for the institution filters, and ``filter-options/`` lists the
location filter's countries and region chips.
``chats/<id>/list/people/<id>/feedback/`` saves the recruiter's verdict and
comment on one listed person, and ``feedback/`` a note about a search or the
tool; both are for the team and change nothing else.
"""

from django.http import Http404, HttpResponse
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from research_ai.permissions import (
    RecruitingChatPermission,
    RecruitingPassPermission,
)
from research_ai.serializers import (
    RecruitingAccessSerializer,
)
from research_ai.services.agent_persistence import AgentConversationBusyError
from research_ai.services.recruiting_chat.access_service import (
    RecruitingAccessService,
)
from research_ai.services.recruiting_chat.contact_service import (
    EmailLookupBusyError,
    RecruitingContactService,
)
from research_ai.services.recruiting_chat.feedback_service import (
    FeedbackError,
    PersonNotListedError,
)
from research_ai.services.recruiting_chat.filter_options import filter_options
from research_ai.services.recruiting_chat.filters import FiltersError
from research_ai.services.recruiting_chat.gate_service import RecruitingGateService
from research_ai.services.recruiting_chat.institution_search import (
    InstitutionSearchError,
    InstitutionSearchService,
)
from research_ai.services.recruiting_chat.limits import RecruitingLimitError
from research_ai.services.recruiting_chat.pass_service import (
    ALREADY_SUBSCRIBED_DETAIL,
    CHECKOUT_FAILED_DETAIL,
    NO_BILLING_DETAIL,
    PASS_REQUIRED_CODE,
    PORTAL_FAILED_DETAIL,
    RecruitingAlreadySubscribedError,
    RecruitingCheckoutError,
    RecruitingNoBillingError,
    RecruitingPassService,
)
from research_ai.services.recruiting_chat.service import RecruitingChatService
from research_ai.services.usage_budget import (
    UsageLimitExceededError,
    UsageWorkInProgressError,
)
from research_ai.throttles import RecruitingFeedbackThrottle
from research_ai.views.assistant_chat_views import (
    AssistantChatCancelView,
    AssistantChatDetailView,
    AssistantChatListCreateView,
    AssistantChatMessageView,
    _get_conversation_or_404,
)

RECRUITING_CHAT_PERMISSIONS = [IsAuthenticated, RecruitingChatPermission]
# The code the email lookup refuses with too, so a client handles one code.
FILTERS_PASS_REQUIRED_CODE = PASS_REQUIRED_CODE
FILTERS_PASS_REQUIRED_DETAIL = "Changing filters comes with the Scientist Finder pass."
TURN_RUNNING_CODE = "turn_running"


def _access_data(access, user) -> dict:
    return RecruitingAccessSerializer(
        {
            "status": access.status,
            "plan": RecruitingAccessService().plan(user),
        }
    ).data


class RecruitingAccessView(APIView):
    """Whether the user may use the tool (``ready``) or not (``unavailable``)."""

    permission_classes = [IsAuthenticated]
    service_class = RecruitingGateService

    def get(self, request):
        access = self.service_class().access(request.user)
        return Response(_access_data(access, request.user))


class RecruitingPassCheckoutView(APIView):
    """Start a Stripe Checkout to subscribe; the body may name ``return_path``."""

    permission_classes = RECRUITING_CHAT_PERMISSIONS
    service_class = RecruitingPassService

    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        try:
            url = self.service_class().create_checkout(
                request.user, data.get("return_path")
            )
        except RecruitingAlreadySubscribedError as error:
            return Response(
                {"detail": ALREADY_SUBSCRIBED_DETAIL, "code": error.code},
                status=status.HTTP_409_CONFLICT,
            )
        except RecruitingCheckoutError as error:
            return Response(
                {"detail": CHECKOUT_FAILED_DETAIL, "code": error.code},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return Response({"checkout_url": url})


class RecruitingPassPortalView(APIView):
    """Open Stripe's billing portal; the body may name ``return_path``.

    Open to any signed-in account: someone who lost access to the tool must
    still be able to cancel.
    """

    permission_classes = [IsAuthenticated]
    service_class = RecruitingPassService

    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        try:
            url = self.service_class().create_portal(
                request.user, data.get("return_path")
            )
        except RecruitingNoBillingError as error:
            return Response(
                {"detail": NO_BILLING_DETAIL, "code": error.code},
                status=status.HTTP_404_NOT_FOUND,
            )
        except RecruitingCheckoutError as error:
            return Response(
                {"detail": PORTAL_FAILED_DETAIL, "code": error.code},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return Response({"portal_url": url})


class RecruitingChatListCreateView(AssistantChatListCreateView):
    """List the user's recruiting chats, or start a new one."""

    permission_classes = RECRUITING_CHAT_PERMISSIONS
    service_class = RecruitingChatService


class RecruitingChatDetailView(AssistantChatDetailView):
    """Read, rename or delete one chat; ``?activity=live`` is the polling form."""

    permission_classes = RECRUITING_CHAT_PERMISSIONS
    service_class = RecruitingChatService

    def delete(self, request, conversation_id):
        service = self.service_class()
        conversation = _get_conversation_or_404(service, request.user, conversation_id)
        try:
            service.delete_conversation(conversation)
        except AgentConversationBusyError:
            return Response(
                {"detail": "The assistant is still working on this conversation."},
                status=status.HTTP_409_CONFLICT,
            )
        return Response(status=status.HTTP_204_NO_CONTENT)


class RecruitingChatMessageView(AssistantChatMessageView):
    """Send a message to one chat; the turn runs asynchronously.

    A free account's limit refuses it with 403 and the limit's ``code``
    (``recruiting_search_limit``, ``recruiting_followup_limit`` or
    ``recruiting_pass_ended``) before any turn or budget is taken.
    """

    permission_classes = RECRUITING_CHAT_PERMISSIONS
    service_class = RecruitingChatService

    def post(self, request, conversation_id):
        try:
            return super().post(request, conversation_id)
        except RecruitingLimitError as error:
            return Response(
                {"detail": error.detail, "code": error.code},
                status=status.HTTP_403_FORBIDDEN,
            )


class RecruitingChatCancelView(AssistantChatCancelView):
    """Stop one chat's in-flight turn."""

    permission_classes = RECRUITING_CHAT_PERMISSIONS
    service_class = RecruitingChatService


class RecruitingListView(APIView):
    """The chat's ranked list, with the people the user removed."""

    permission_classes = RECRUITING_CHAT_PERMISSIONS

    def get(self, request, conversation_id):
        service = RecruitingChatService()
        conversation = _get_conversation_or_404(service, request.user, conversation_id)
        return Response(service.get_list(conversation))


class RecruitingListPersonView(APIView):
    """Remove one person from the list; the agent cannot add them back."""

    permission_classes = RECRUITING_CHAT_PERMISSIONS

    def delete(self, request, conversation_id, openalex_id):
        service = RecruitingChatService()
        conversation = _get_conversation_or_404(service, request.user, conversation_id)
        summary = service.remove_person(conversation, openalex_id)
        if summary is None:
            raise Http404
        return Response(summary)


class RecruitingListPersonEmailView(APIView):
    """Look up one listed person's public email address (extended accounts).

    Marks them ``searching`` and queues the lookup; 202 with the person. The
    list's ``list_updated`` event says when the result is stored.
    """

    permission_classes = [*RECRUITING_CHAT_PERMISSIONS, RecruitingPassPermission]
    service_class = RecruitingContactService

    def post(self, request, conversation_id, openalex_id):
        conversation = _get_conversation_or_404(
            RecruitingChatService(), request.user, conversation_id
        )
        try:
            person = self.service_class().request_lookup(conversation, openalex_id)
        except UsageLimitExceededError as error:
            return _usage_limit_response(error)
        except EmailLookupBusyError:
            return Response(
                {
                    "detail": "Too many email lookups are already running. "
                    "Please wait for one to finish.",
                    "code": "email_lookup_busy",
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        if person is None:
            raise Http404
        return Response(person, status=status.HTTP_202_ACCEPTED)


class RecruitingListPersonFeedbackView(APIView):
    """Save the recruiter's feedback on one listed person, replacing any before.

    The body is ``verdict`` (``good_fit``, ``not_a_fit`` or empty) and
    ``comment``; with neither, the feedback is cleared. Answers ``feedback``
    as the list shows it (null once cleared). 404 when they are not on the
    list, 400 with a field-keyed body for values it does not accept.
    """

    permission_classes = RECRUITING_CHAT_PERMISSIONS
    throttle_classes = [RecruitingFeedbackThrottle]

    def put(self, request, conversation_id, openalex_id):
        service = RecruitingChatService()
        conversation = _get_conversation_or_404(service, request.user, conversation_id)
        try:
            feedback = service.set_person_feedback(
                conversation, openalex_id, request.data
            )
        except FeedbackError as error:
            return Response(error.errors, status=status.HTTP_400_BAD_REQUEST)
        except PersonNotListedError:
            raise Http404
        return Response({"feedback": feedback})


class RecruitingFeedbackView(APIView):
    """Keep a note for the team: ``comment``, and ``conversation_id`` when it
    is about one search (404 unless it is the user's own). 201 when kept."""

    permission_classes = RECRUITING_CHAT_PERMISSIONS
    throttle_classes = [RecruitingFeedbackThrottle]

    def post(self, request):
        service = RecruitingChatService()
        data = request.data if isinstance(request.data, dict) else {}
        conversation_id = data.get("conversation_id")
        conversation = None
        if conversation_id is not None:
            if not isinstance(conversation_id, int) or isinstance(
                conversation_id, bool
            ):
                return Response(
                    {"conversation_id": ["Must be a search's id."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            conversation = _get_conversation_or_404(
                service, request.user, conversation_id
            )
        try:
            service.add_feedback_note(request.user, request.data, conversation)
        except FeedbackError as error:
            return Response(error.errors, status=status.HTTP_400_BAD_REQUEST)
        return Response(status=status.HTTP_201_CREATED)


class RecruitingListExportView(APIView):
    """The list as a CSV download."""

    permission_classes = RECRUITING_CHAT_PERMISSIONS

    def get(self, request, conversation_id):
        service = RecruitingChatService()
        conversation = _get_conversation_or_404(service, request.user, conversation_id)
        response = HttpResponse(
            service.export_csv(conversation), content_type="text/csv; charset=utf-8"
        )
        response["Content-Disposition"] = (
            f'attachment; filename="recruiting-list-{conversation.id}.csv"'
        )
        return response


def _pass_required_response() -> Response:
    return Response(
        {"detail": FILTERS_PASS_REQUIRED_DETAIL, "code": FILTERS_PASS_REQUIRED_CODE},
        status=status.HTTP_403_FORBIDDEN,
    )


def _turn_running_response() -> Response:
    return Response(
        {
            "detail": "The assistant is still working on this search.",
            "code": TURN_RUNNING_CODE,
        },
        status=status.HTTP_409_CONFLICT,
    )


def _usage_limit_response(error: UsageLimitExceededError) -> Response:
    return Response(
        {
            "detail": "Daily AI usage limit reached.",
            "code": error.code,
            **error.status.as_dict(),
        },
        status=status.HTTP_429_TOO_MANY_REQUESTS,
    )


class RecruitingFiltersView(APIView):
    """Replace the search's filters; prunes the list and has it refilled.

    403 ``recruiting_pass_required`` without extended access, 409 ``turn_running`` while
    a turn runs, 400 with a field-keyed body for invalid filters.
    """

    permission_classes = RECRUITING_CHAT_PERMISSIONS
    service_class = RecruitingChatService

    def put(self, request, conversation_id):
        service = self.service_class()
        conversation = _get_conversation_or_404(service, request.user, conversation_id)
        if not service.may_edit_filters(request.user):
            return _pass_required_response()
        try:
            result = service.update_filters(conversation, request.data)
        except AgentConversationBusyError:
            return _turn_running_response()
        except UsageWorkInProgressError as error:
            return Response(
                {"detail": str(error), "code": error.code},
                status=status.HTTP_409_CONFLICT,
            )
        except FiltersError as error:
            return Response(error.errors, status=status.HTTP_400_BAD_REQUEST)
        return Response(result)


class RecruitingRefillView(APIView):
    """Try again to refill the list, after a refill that failed or never ran.

    202 with ``refill`` and the list's summary. 403 and 409 are as for
    ``filters/``; 429 when the daily AI budget is spent.
    """

    permission_classes = RECRUITING_CHAT_PERMISSIONS
    service_class = RecruitingChatService

    def post(self, request, conversation_id):
        service = self.service_class()
        conversation = _get_conversation_or_404(service, request.user, conversation_id)
        if not service.may_edit_filters(request.user):
            return _pass_required_response()
        try:
            result = service.retry_refill(conversation)
        except AgentConversationBusyError:
            return _turn_running_response()
        except UsageWorkInProgressError as error:
            return Response(
                {"detail": str(error), "code": error.code},
                status=status.HTTP_409_CONFLICT,
            )
        except UsageLimitExceededError as error:
            return _usage_limit_response(error)
        return Response(result, status=status.HTTP_202_ACCEPTED)


class RecruitingInstitutionSearchView(APIView):
    """Institutions matching ``q`` (at least two characters), for the pickers."""

    permission_classes = RECRUITING_CHAT_PERMISSIONS
    service_class = InstitutionSearchService

    def get(self, request):
        try:
            results = self.service_class().search(request.query_params.get("q", ""))
        except ValueError as error:
            return Response({"q": [str(error)]}, status=status.HTTP_400_BAD_REQUEST)
        except InstitutionSearchError:
            return Response(
                {"detail": "Institution search is unavailable; try again."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return Response({"results": results})


class RecruitingFilterOptionsView(APIView):
    """The location filter's countries, the rail's chips and named regions."""

    permission_classes = RECRUITING_CHAT_PERMISSIONS

    def get(self, request):
        return Response(filter_options())
