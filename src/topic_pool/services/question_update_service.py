"""Tell the people behind a question what happened to it."""

from enum import StrEnum

from mailing_list.services import EmailService
from notification.models import Notification
from notification.services import NotificationService
from topic_pool.models import PoolQuestion, PoolRound
from topic_pool.services.pool_state import backers_by_pot
from user.models import User


class Update(StrEnum):
    ENOUGH_BACKERS = "ENOUGH_BACKERS"
    APPROVED = "APPROVED"
    NEEDS_REWORDING = "NEEDS_REWORDING"
    REWORDED = "REWORDED"
    DECLINED = "DECLINED"
    ROUND_PAID = "ROUND_PAID"
    ROLLED_OVER = "ROLLED_OVER"
    STUDY_PICKED = "STUDY_PICKED"


class QuestionUpdateService:
    """Notify and email a question's asker and backers."""

    def __init__(
        self,
        notification_service: NotificationService | None = None,
        email_service: EmailService | None = None,
    ) -> None:
        self._notifications = notification_service or NotificationService()
        self._emails = email_service or EmailService()

    def send(self, question_id: int, update: str, facts: dict[str, str]) -> int:
        """Send one update to everyone behind the question. Returns how many."""
        question = PoolQuestion.objects.select_related(
            "topic_pool", "grant__funding_pool", "grant__unified_document"
        ).get(id=question_id)
        document = question.grant.unified_document
        title = document.get_display_title()
        subject, body = self._words(question, title, Update(update), facts)
        link = document.frontend_view_link()
        sender = User.objects.get_community_account()

        people = self._people(question)
        for user in people:
            self._notifications.try_send(
                Notification.POOL_QUESTION_UPDATE,
                recipient=user,
                action_user=sender,
                item=question,
                unified_document=document,
                extra={"update": str(update), "title": title, "message": subject},
            )
        self._emails.send_email(
            [user.email for user in people],
            subject,
            {
                "subject": subject,
                "body": body,
                "preserve_linebreaks": True,
                "cta_url": link,
                "cta_label": "See the question",
            },
            template="general_branded_email",
        )
        return len(people)

    @staticmethod
    def _people(question: PoolQuestion) -> list[User]:
        backers = backers_by_pot([question.pot.id]).get(question.pot.id, [])
        ids = {backer.user_id for backer in backers}
        if question.asked_by_id:
            ids.add(question.asked_by_id)
        return list(
            User.objects.filter(
                id__in=ids, is_active=True, is_suspended=False
            ).order_by("id")
        )

    @staticmethod
    def _words(
        question: PoolQuestion, title: str, update: Update, facts: dict[str, str]
    ) -> tuple[str, str]:
        """Subject and body of an update."""
        pool = question.topic_pool.name
        current = question.topic_pool.rounds.filter(
            status=PoolRound.Status.OPEN
        ).first()
        when = f" on {current.closes_on:%B} {current.closes_on.day}" if current else ""
        match update:
            case Update.ENOUGH_BACKERS:
                return (
                    f"{facts['backers']} people back “{title}”",
                    "That is enough for the next step. A reviewer now checks whether "
                    "a study could answer it.",
                )
            case Update.APPROVED:
                return (
                    f"“{title}” is in the round",
                    "A reviewer says a study could answer it. It gets a part of the "
                    f"{pool} pool when the round closes{when}.\n\n"
                    "The more people back it, the bigger that part is.",
                )
            case Update.NEEDS_REWORDING:
                return (
                    f"“{title}” needs a new wording",
                    f"The reviewer wrote: {facts['note']}\n\n"
                    "The person who asked can now change the wording. What you gave "
                    "stays with the question until then.",
                )
            case Update.REWORDED:
                return (
                    f"A question you’re part of now reads: “{title}”",
                    "It has a new wording after a reviewer’s note, and is back with "
                    "a reviewer.",
                )
            case Update.DECLINED:
                return (
                    f"“{title}” can’t be tested",
                    f"The reviewer wrote: {facts['note']}\n\n"
                    "If you backed it, what you gave is back in your account, fees "
                    "included. Card payments come back as funding credits, which you "
                    "can use to back another question.",
                )
            case Update.ROUND_PAID:
                return (
                    f"“{title}” got ${facts['match']} from the pool",
                    f"The round closed. {facts['backers']} people gave "
                    f"${facts['pledged']} and the {pool} pool added "
                    f"${facts['match']}, so there is ${facts['total']} for studies."
                    "\n\nNext, ResearchHub picks from the studies scientists "
                    "proposed. We’ll tell you which.",
                )
            case Update.ROLLED_OVER:
                return (
                    f"“{title}” moves to the next round",
                    "The round closed before this question was ready for it. What you "
                    f"gave stays with it. The next round closes{when}.\n\n"
                    "Sharing it is the best way to find more backers.",
                )
            case Update.STUDY_PICKED:
                months = facts["months"]
                return (
                    f"A study will look into “{title}”",
                    f"{facts['author']} will run “{facts['study']}”. It costs "
                    f"${facts['price']} and takes {months} "
                    f"{'month' if months == '1' else 'months'}.\n\n"
                    "The first part is paid now, from the money you and the pool "
                    "put in.",
                )
