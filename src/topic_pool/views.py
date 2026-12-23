from contextlib import contextmanager

from django.shortcuts import get_object_or_404
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from topic_pool.models import PoolQuestion
from topic_pool.serializers import (
    AskQuestionSerializer,
    AwardSerializer,
    CloseRoundSerializer,
    GiveSerializer,
    PoolBackerSerializer,
    PoolQuestionSerializer,
    ProposeSerializer,
    ReviewSerializer,
    RewordSerializer,
    RoundPlanSerializer,
    TopicPoolSerializer,
)
from topic_pool.services.pool_state import (
    load_states,
    pools_for_reading,
    visible_questions,
)
from topic_pool.services.proposal_service import ProposalService
from topic_pool.services.question_service import QuestionService
from topic_pool.services.round_close_service import RoundCloseService
from topic_pool.throttles import AskQuestionThrottle, GiveThrottle, ProposeThrottle
from user.permissions import IsModerator


def _validated(serializer_class, request) -> dict:
    serializer = serializer_class(data=request.data)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


@contextmanager
def _reported():
    """Answer 400 with the reason when a service refuses."""
    try:
        yield
    except ValueError as error:
        raise ValidationError({"message": str(error)}) from error


class BackersPagination(PageNumberPagination):
    page_size = 500


class TopicPoolViewSet(GenericViewSet):
    """Funding pools, each with its open round and questions."""

    permission_classes = [AllowAny]
    lookup_field = "slug"

    def get_queryset(self):
        return pools_for_reading(self.request.user)

    def _data(self, pools):
        states = load_states(pools, self.request.user)
        context = {
            **self.get_serializer_context(),
            "states": {state.pool.id: state for state in states},
        }
        return TopicPoolSerializer(pools, many=True, context=context).data

    def list(self, request):
        return Response({"results": self._data(list(self.get_queryset()))})

    def retrieve(self, request, slug=None):
        return Response(self._data([self.get_object()])[0])

    @action(
        detail=True,
        methods=["post"],
        permission_classes=[IsAuthenticated],
        throttle_classes=[GiveThrottle],
    )
    def give(self, request, slug=None):
        """Give to the whole topic from funding credits or RSC. The fee is added."""
        data = _validated(GiveSerializer, request)
        pool = self.get_object()
        with _reported():
            QuestionService().give(
                request.user, pool.pot, data["amount_usd"], data["use_credits"]
            )
        return self.retrieve(request, slug)

    @action(detail=True, methods=["get", "post"], permission_classes=[IsModerator])
    def close_round(self, request, slug=None):
        """GET shows what closing would pay. POST does it, given the fingerprint."""
        pool = self.get_object()
        service = RoundCloseService()
        with _reported():
            if request.method == "GET":
                return Response(
                    RoundPlanSerializer(service.plan(pool, request.user)).data
                )
            data = _validated(CloseRoundSerializer, request)
            service.close(pool, request.user, **data)
        return self.retrieve(request, slug)


class PoolQuestionViewSet(GenericViewSet):
    """Questions people back in a funding pool."""

    permission_classes = [AllowAny]
    lookup_field = "slug"

    def get_queryset(self):
        return visible_questions(self.request.user)

    def _states(self, questions):
        # A question's share depends on every other one in its round, so whole
        # pools are read. The pool may be private while its asker sees a question.
        pools = {question.topic_pool_id: question.topic_pool for question in questions}
        states = load_states(pools.values(), self.request.user)
        return {state.pool.id: state for state in states}

    def _data(self, questions):
        states = self._states(questions)
        # Serialize the instances read with their relations.
        loaded = {
            question.id: question
            for state in states.values()
            for question in state.questions
        }
        context = {**self.get_serializer_context(), "states": states}
        return PoolQuestionSerializer(
            [loaded[question.id] for question in questions], many=True, context=context
        ).data

    def list(self, request):
        questions = self.get_queryset().select_related(
            "topic_pool__grant__funding_pool"
        )
        status = request.query_params.get("status")
        if status in PoolQuestion.Status.values:
            questions = questions.filter(status=status)
        questions = self.paginate_queryset(questions.order_by("-id"))
        return self.get_paginated_response(self._data(questions))

    def retrieve(self, request, slug=None):
        return Response(self._data([self._get_question(slug)])[0])

    def _get_question(self, slug) -> PoolQuestion:
        return get_object_or_404(
            self.get_queryset().select_related("topic_pool__grant__funding_pool"),
            slug=slug,
        )

    @action(detail=True, methods=["get"])
    def backers(self, request, slug=None):
        """Everyone who backed the question, in the order they first did."""
        question = self._get_question(slug)
        state = self._states([question])[question.topic_pool_id]
        paginator = BackersPagination()
        page = paginator.paginate_queryset(
            state.counted_backers(question), request, view=self
        )
        context = {**self.get_serializer_context(), "state": state}
        return paginator.get_paginated_response(
            PoolBackerSerializer(page, many=True, context=context).data
        )

    def get_permissions(self):
        if self.action == "create":
            return [IsAuthenticated()]
        return super().get_permissions()

    def get_throttles(self):
        if self.action == "create":
            return [AskQuestionThrottle()]
        return super().get_throttles()

    def create(self, request):
        """Ask a question."""
        data = _validated(AskQuestionSerializer, request)
        pool = get_object_or_404(pools_for_reading(request.user), slug=data["pool"])
        question = QuestionService().ask(
            request.user, pool, title=data["title"], detail=data.get("detail", "")
        )
        return Response(self._data([self._get_question(question.slug)])[0], status=201)

    @action(
        detail=True,
        methods=["post"],
        permission_classes=[IsAuthenticated],
        throttle_classes=[GiveThrottle],
    )
    def pledge(self, request, slug=None):
        """Back a question from funding credits or RSC. The fee is added.

        A card pledge goes through the payment intent endpoint with the
        question's ``funding_pool_id``.
        """
        data = _validated(GiveSerializer, request)
        question = self._get_question(slug)
        with _reported():
            QuestionService().give(
                request.user, question.pot, data["amount_usd"], data["use_credits"]
            )
        return self.retrieve(request, slug)

    @action(detail=True, methods=["post"], permission_classes=[IsAuthenticated])
    def review(self, request, slug=None):
        """A reviewer's verdict: could a study answer this question?"""
        if not request.user.is_moderator_or_editor():
            raise PermissionDenied("Only reviewers can do this")
        data = _validated(ReviewSerializer, request)
        with _reported():
            QuestionService().review(
                self._get_question(slug),
                request.user,
                verdict=data.pop("verdict"),
                note=data.pop("note"),
                check=data,
            )
        return self.retrieve(request, slug)

    @action(detail=True, methods=["post"], permission_classes=[IsAuthenticated])
    def reword(self, request, slug=None):
        """The asker's new wording, after a reviewer sent the question back."""
        data = _validated(RewordSerializer, request)
        question = self._get_question(slug)
        if question.asked_by_id != request.user.id and not request.user.moderator:
            raise PermissionDenied("Only the person who asked can do this")
        with _reported():
            QuestionService().reword(question, data["title"])
        return self.retrieve(request, slug)

    @action(
        detail=True,
        methods=["post"],
        permission_classes=[IsAuthenticated],
        throttle_classes=[ProposeThrottle],
    )
    def proposal(self, request, slug=None):
        """A scientist's plan and price for answering the question."""
        data = _validated(ProposeSerializer, request)
        with _reported():
            ProposalService().propose(request.user, self._get_question(slug), **data)
        return self.retrieve(request, slug)

    @action(detail=True, methods=["post"], permission_classes=[IsModerator])
    def award(self, request, slug=None):
        """Pick a study and pay its first part. Staff pick once the round closed."""
        data = _validated(AwardSerializer, request)
        proposal = get_object_or_404(
            self._get_question(slug).proposals, id=data["proposal_id"]
        )
        with _reported():
            ProposalService().award(proposal, request.user)
        return self.retrieve(request, slug)
