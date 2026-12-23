from django.db import transaction

from researchhub.celery import QUEUE_NOTIFICATION, app
from topic_pool.models import PoolQuestion


@app.task(queue=QUEUE_NOTIFICATION)
def send_question_update(question_id: int, update: str, facts: dict[str, str]) -> int:
    from topic_pool.services.question_update_service import QuestionUpdateService

    return QuestionUpdateService().send(question_id, update, facts)


def queue_question_update(question: PoolQuestion, update: str, **facts) -> None:
    """Send an update once the change it tells about is saved."""
    values = {name: str(value) for name, value in facts.items()}
    transaction.on_commit(
        lambda: send_question_update.delay(question.id, str(update), values),
        robust=True,
    )
