from django.shortcuts import get_object_or_404
from rest_framework.decorators import action
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from topic_pool.models import PoolQuestion
from topic_pool.serializers import (
    PoolBackerSerializer,
    PoolQuestionSerializer,
    TopicPoolSerializer,
)
from topic_pool.services.pool_state import (
    load_states,
    pools_for_reading,
    visible_questions,
)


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
