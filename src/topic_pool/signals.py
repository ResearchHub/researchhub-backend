from django.dispatch import receiver

from purchase.events import funding_pool_contributed
from purchase.models import Grant
from topic_pool.services.question_service import QuestionService


@receiver(funding_pool_contributed, dispatch_uid="topic_pool_question_backed")
def check_question_backers(sender, pool, **kwargs):
    """Money reaches a question by card, credits or RSC: all of them end here."""
    if pool.grant.kind == Grant.Kind.POOL_QUESTION:
        QuestionService().check_backers(pool.grant.pool_question.id)
