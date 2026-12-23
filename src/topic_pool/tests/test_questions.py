from decimal import Decimal
from io import StringIO
from unittest.mock import MagicMock, patch

from django.core.management import CommandError, call_command

from notification.models import Notification
from purchase.models import Grant, Purchase
from reputation.models import Distribution
from topic_pool.models import PoolQuestion, QuestionReview
from topic_pool.services.question_service import QuestionService
from topic_pool.services.question_update_service import (
    QuestionUpdateService,
    Update,
)
from topic_pool.tests.helpers import TopicPoolTestCase
from user.constants.risk_score_constants import TRUSTED_THRESHOLD
from user.models import User
from user.related_models.risk_score_model import RiskScore

Status = PoolQuestion.Status
TITLE = "Does regular sauna slow aging?"


class QuestionTestCase(TopicPoolTestCase):
    def setUp(self):
        super().setUp()
        User.objects.create(email="revenue@researchhub.com", username="revenue")
        User.objects.create(
            email="revenue1@researchhub.foundation", username="dao_account"
        )
        patcher = patch("topic_pool.tasks.send_question_update")
        self.updates = patcher.start().delay
        self.addCleanup(patcher.stop)

    def post(self, user, path, **body):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client_for(user).post(f"/api/{path}/", body, format="json")

    def sent(self) -> list[str]:
        return [call.args[1] for call in self.updates.call_args_list]


class AskTests(QuestionTestCase):
    def ask(self, user, **body):
        return self.post(
            user, "pool_question", **{"title": TITLE, "pool": "healthspan", **body}
        )

    def test_new_askers_wait_for_a_moderator(self):
        # Act
        response = self.ask(self.asker, detail="I love saunas.")

        # Assert
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertTrue(data["awaiting_approval"])
        self.assertEqual(data["slug"], "does-regular-sauna-slow-aging")
        self.assertEqual(data["detail"], "I love saunas.")
        self.assertEqual(
            self.client_for().get(f"/api/pool_question/{data['slug']}/").status_code,
            404,
        )

    def test_trusted_askers_are_public_at_once(self):
        # Arrange
        RiskScore.objects.update_or_create(
            user=self.asker, defaults={"score": TRUSTED_THRESHOLD}
        )

        # Act
        response = self.ask(self.asker)

        # Assert
        self.assertFalse(response.json()["awaiting_approval"])

    def test_same_question_twice_gets_its_own_address(self):
        # Act
        slugs = {self.ask(self.asker).json()["slug"] for _ in range(2)}

        # Assert
        self.assertEqual(len(slugs), 2)

    def test_rejects_bad_questions(self):
        # Act / Assert
        self.assertEqual(self.ask(self.asker, title="Why?").status_code, 400)
        self.assertEqual(self.ask(self.asker, pool="nope").status_code, 404)
        self.assertIn(self.ask(None).status_code, (401, 403))


class PledgeTests(QuestionTestCase):
    def pledge(self, user, slug="sauna", **body):
        return self.post(
            user, f"pool_question/{slug}/pledge", **{"amount_usd": 25, **body}
        )

    def test_backer_pays_the_fee_on_top(self):
        # Arrange
        question = self.make_question()
        self.add_balance(self.asker, 100)

        # Act
        data = self.pledge(self.asker).json()

        # Assert: $25 is 50 RSC, plus 9%
        question.pot.refresh_from_db()
        self.assertEqual(question.pot.amount_holding, 50)
        self.assertEqual(self.asker.get_funding_credits_balance(), Decimal("45.5"))
        self.assertEqual(data["viewer"]["pledged_usd"], 25)
        self.assertEqual(data["backers"]["count"], 1)

    def test_can_pay_from_rsc_instead_of_credits(self):
        # Arrange
        self.make_question()
        self.add_balance(self.asker, 100, credits=False)

        # Act
        credits = self.pledge(self.asker)
        rsc = self.pledge(self.asker, use_credits=False)

        # Assert
        self.assertEqual(credits.status_code, 400)
        self.assertIn("Insufficient", str(credits.json()))
        self.assertEqual(rsc.status_code, 200)

    def test_enough_backers_send_it_to_review_once(self):
        # Arrange
        self.pool.backers_needed = 2
        self.pool.save()
        question = self.make_question()
        people = self.people(3)
        for user in people:
            self.add_balance(user, 200)

        # Act / Assert
        self.pledge(people[0])
        self.pledge(people[0])
        question.refresh_from_db()
        self.assertEqual(question.status, Status.GATHERING)

        self.pledge(people[1])
        self.pledge(people[2])
        question.refresh_from_db()
        self.assertEqual(question.status, Status.IN_REVIEW)
        self.assertEqual(self.sent(), [Update.ENOUGH_BACKERS])

    def test_rfp_contribution_endpoint_counts_as_a_backer_too(self):
        """Cards and the existing checkout contribute to the pot directly."""
        # Arrange
        self.pool.backers_needed = 1
        self.pool.save()
        question = self.make_question()
        self.add_balance(self.asker, 100)

        # Act
        response = self.post(
            self.asker,
            f"funding_pool/{question.pot.id}/create_contribution",
            amount=20,
            amount_currency="RSC",
            use_credits=True,
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        question.refresh_from_db()
        self.assertEqual(question.status, Status.IN_REVIEW)

    def test_cannot_back_a_question_that_takes_no_money(self):
        # Arrange
        self.add_balance(self.asker, 500)
        self.make_question("pending", document_status="PENDING")
        declined = self.make_question("declined", Status.DECLINED)
        Grant.objects.filter(id=declined.grant_id).update(status=Grant.CLOSED)

        # Act / Assert
        for slug in ("pending", "declined"):
            with self.subTest(slug):
                self.assertEqual(self.pledge(self.asker, slug).status_code, 400)
        self.assertEqual(self.asker.get_funding_credits_balance(), 500)

    def test_amount_limits(self):
        # Arrange
        self.make_question()

        # Act / Assert
        for amount in (0, 0.5, -5, 1_000_000):
            with self.subTest(amount):
                self.assertEqual(
                    self.pledge(self.asker, amount_usd=amount).status_code, 400
                )

    def test_give_to_the_whole_topic(self):
        # Arrange
        self.add_balance(self.asker, 100)

        # Act
        response = self.post(self.asker, "topic_pool/healthspan/give", amount_usd=25)

        # Assert
        self.assertEqual(response.json()["viewer"]["given_usd"], 25)
        self.assertEqual(response.json()["round"]["total_usd"], 25)

    def test_monthly_gifts_are_refused(self):
        # Act
        response = self.post(
            self.asker, "topic_pool/healthspan/give", amount_usd=25, monthly=True
        )

        # Assert
        self.assertEqual(response.status_code, 400)


class ReviewTests(QuestionTestCase):
    def setUp(self):
        super().setUp()
        self.question = self.make_question(status=Status.IN_REVIEW)

    def review(self, user, verdict, **body):
        return self.post(
            user,
            "pool_question/sauna/review",
            **{"verdict": verdict, "note": "Because.", **body},
        )

    def test_only_reviewers_can_review(self):
        # Act / Assert
        self.assertEqual(self.review(self.asker, "APPROVED").status_code, 403)
        self.assertFalse(QuestionReview.objects.exists())

    def test_approved_question_joins_the_round(self):
        # Act
        data = self.review(
            self.moderator, "APPROVED", how="A trial.", yes_if="Yes.", no_if="No."
        ).json()

        # Assert
        self.assertEqual(data["status"], Status.IN_ROUND)
        self.assertEqual(data["review"]["note"], "Because.")
        self.assertEqual(data["check"]["how"], "A trial.")
        self.assertEqual(self.sent(), [Update.APPROVED])

    def test_a_question_is_reviewed_once(self):
        # Arrange
        self.review(self.moderator, "APPROVED")

        # Act / Assert
        self.assertEqual(self.review(self.moderator, "DECLINED").status_code, 400)

    def test_reviewer_cannot_review_their_own_question(self):
        # Arrange
        self.question.asked_by = self.moderator
        self.question.save()

        # Act / Assert
        self.assertEqual(self.review(self.moderator, "APPROVED").status_code, 400)

    def test_declining_returns_the_money_as_it_was_paid(self):
        # Arrange
        self.add_balance(self.asker, 109)
        payer = self.people(1)[0]
        self.add_balance(payer, 109, credits=False)
        service = QuestionService()
        service.give(self.asker, self.question.pot, Decimal(50), use_credits=True)
        service.give(payer, self.question.pot, Decimal(50), use_credits=False)
        self.assertEqual(self.asker.get_funding_credits_balance(), 0)

        # Act
        response = self.review(self.moderator, "DECLINED")

        # Assert
        self.assertEqual(response.json()["status"], Status.DECLINED)
        self.assertEqual(self.asker.get_funding_credits_balance(), 109)
        self.assertEqual(payer.get_available_balance(), 109)
        self.question.pot.refresh_from_db()
        self.assertEqual(self.question.pot.amount_holding, 0)
        self.assertEqual(self.sent(), [Update.DECLINED])

    def test_declining_a_question_without_money_works(self):
        # Act / Assert
        self.assertEqual(self.review(self.moderator, "DECLINED").status_code, 200)

    def test_asker_rewords_and_it_goes_back_to_review(self):
        # Arrange
        self.review(self.moderator, "NEEDS_REWORDING")
        title = "Does sauna lower blood pressure in adults?"

        # Act
        stranger = self.post(
            self.people(1)[0], "pool_question/sauna/reword", title=title
        )
        asker = self.post(self.asker, "pool_question/sauna/reword", title=title)
        again = self.post(self.asker, "pool_question/sauna/reword", title=title)

        # Assert
        self.assertEqual(stranger.status_code, 403)
        self.assertEqual(asker.json()["title"], title)
        self.assertEqual(asker.json()["status"], Status.IN_REVIEW)
        self.assertEqual(again.status_code, 400)
        self.assertEqual(self.sent(), [Update.NEEDS_REWORDING, Update.REWORDED])


class QuestionUpdateTests(TopicPoolTestCase):
    def setUp(self):
        super().setUp()
        self.question = self.make_question()
        self.backer, self.suspended = self.people(2)
        for user in (self.backer, self.suspended):
            self.give(self.question.pot, user, 5)
        self.suspended.is_suspended = True
        self.suspended.save()
        self.emails = MagicMock()
        self.service = QuestionUpdateService(email_service=self.emails)

    def test_reaches_the_asker_and_backers_once_each(self):
        # Arrange
        self.give(self.question.pot, self.asker, 5)

        # Act
        self.service.send(self.question.id, Update.APPROVED, {})

        # Assert
        recipients, subject, context = self.emails.send_email.call_args.args
        self.assertEqual(
            sorted(recipients), ["asker@example.com", "backer0@example.com"]
        )
        self.assertIn("is in the round", subject)
        self.assertIn("February 15", context["body"])
        self.assertTrue(context["cta_url"].endswith("/pools/questions/sauna"))
        notices = Notification.objects.filter(
            notification_type=Notification.POOL_QUESTION_UPDATE
        )
        self.assertEqual(notices.count(), 2)
        self.assertIn("in the round", notices[0].body[0]["value"])
        self.assertTrue(notices[0].navigation_url.endswith("/pools/questions/sauna"))

    def test_every_update_has_words(self):
        # Act / Assert
        for update in Update:
            with self.subTest(update):
                self.service.send(
                    self.question.id,
                    update,
                    {
                        "note": "Because.",
                        "backers": "10",
                        "pledged": "100",
                        "match": "900",
                        "total": "1,000",
                        "study": "A trial",
                        "author": "Ada",
                        "price": "500",
                        "months": "1",
                    },
                )
                _, subject, context = self.emails.send_email.call_args.args
                self.assertTrue(subject and context["body"])


class GrantPoolCreditsTests(TopicPoolTestCase):
    def run_command(self, *emails):
        call_command(
            "grant_pool_credits",
            *emails,
            "--usd=25",
            "--reason=Trial",
            stdout=StringIO(),
        )

    def test_gives_credits_that_can_back_a_question(self):
        # Act
        self.run_command("asker@example.com", "asker@example.com")

        # Assert
        self.assertEqual(self.asker.get_funding_credits_balance(), 50)
        self.assertEqual(self.asker.get_available_balance(), 0)
        gift = Distribution.objects.get(recipient=self.asker)
        self.assertEqual(gift.distribution_type, "GIFT_FOR_FUNDING")

    def test_an_unknown_email_gives_nobody_credits(self):
        # Act / Assert
        with self.assertRaises(CommandError):
            self.run_command("asker@example.com", "nobody@example.com")
        self.assertEqual(self.asker.get_funding_credits_balance(), 0)
        self.assertFalse(Purchase.objects.exists())
