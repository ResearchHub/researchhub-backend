from datetime import date
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import CommandError, call_command

from purchase.models import Grant
from purchase.services.funding_pool_refund_service import FundingPoolRefundService
from topic_pool.models import PoolQuestion, PoolRound, RoundMatch
from topic_pool.services.question_service import QuestionService
from topic_pool.services.question_update_service import (
    QuestionUpdateService,
    Update,
)
from topic_pool.services.round_close_service import RoundCloseService
from topic_pool.tests.helpers import TopicPoolTestCase
from user.models import User

Status = PoolQuestion.Status


class RoundCloseTests(TopicPoolTestCase):
    """$1000 in a round: 10 people back sauna, 2 back creatine."""

    def setUp(self):
        super().setUp()
        User.objects.create(email="revenue@researchhub.com", username="revenue")
        User.objects.create(
            email="revenue1@researchhub.foundation", username="dao_account"
        )
        patcher = patch("topic_pool.tasks.send_question_update")
        self.updates = patcher.start().delay
        self.addCleanup(patcher.stop)

        self.pool.question_share_cap = Decimal(1)
        self.pool.save()
        self.partner = User.objects.create(email="partner@x.org", username="partner")
        self.commit(600)
        self.commit(400, kind="PARTNER", giver=self.partner)
        self.add_balance(self.bank, 10_000, credits=False)
        self.add_balance(self.partner, 10_000, credits=False)

        self.sauna = self.make_question("sauna", Status.IN_ROUND)
        self.creatine = self.make_question("creatine", Status.IN_ROUND)
        self.backers = self.people(12)
        for user in self.backers[:10]:
            self.give(self.sauna.pot, user, 10)
        for user in self.backers[10:]:
            self.give(self.creatine.pot, user, 50)

    def preview(self, user=None):
        return self.client_for(user or self.moderator).get(
            "/api/topic_pool/healthspan/close_round/"
        )

    def close(self, fingerprint=None, early=True, user=None):
        if fingerprint is None:
            fingerprint = self.preview().json()["fingerprint"]
        with self.captureOnCommitCallbacks(execute=True):
            return self.client_for(user or self.moderator).post(
                "/api/topic_pool/healthspan/close_round/",
                {"fingerprint": fingerprint, "early": early},
                format="json",
            )

    def held(self, question) -> Decimal:
        question.pot.refresh_from_db()
        return question.pot.amount_holding

    def assert_nothing_happened(self):
        self.round.refresh_from_db()
        self.assertEqual(self.round.status, PoolRound.Status.OPEN)
        self.assertFalse(RoundMatch.objects.exists())
        self.assertEqual(self.held(self.sauna), 200)
        self.assertEqual(self.bank.get_available_balance(), 10_000)

    def test_preview_shows_the_split_and_changes_nothing(self):
        # Act
        data = self.preview().json()

        # Assert
        self.assertEqual(
            {q["slug"]: q["amount_usd"] for q in data["questions"]},
            {"sauna": 900, "creatine": 100},
        )
        self.assertEqual(
            {c["label"]: c["pays_usd"] for c in data["commitments"]},
            {"Researchhub": 600, "Partner": 400},
        )
        self.assertEqual(data["left_over_usd"], 0)
        self.assertEqual(len(data["questions"][0]["backers"]), 10)
        self.assert_nothing_happened()

    def test_closing_moves_the_match_into_the_questions(self):
        # Act
        response = self.close()

        # Assert: $1 is 2 RSC, on top of the 200 RSC pledged to each
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.held(self.sauna), 200 + 1800)
        self.assertEqual(self.held(self.creatine), 200 + 200)
        self.pool.pot.refresh_from_db()
        self.assertEqual(self.pool.pot.amount_holding, 0)
        self.assertEqual(self.pool.pot.amount_distributed, 2000)
        match = RoundMatch.objects.get(question=self.sauna)
        self.assertEqual((match.amount_usd, match.backers), (900, 10))

    def test_commitments_are_paid_now_with_the_fee_on_top(self):
        # Act
        self.close()

        # Assert: 1200 and 800 RSC, plus 9%
        self.assertEqual(self.bank.get_available_balance(), 10_000 - 1308)
        self.assertEqual(self.partner.get_available_balance(), 10_000 - 872)

    def test_gifts_to_the_topic_are_used_before_commitments(self):
        # Arrange
        self.give(self.pool.pot, self.asker, 1000)
        self.pool.question_share_cap = Decimal("0.25")
        self.pool.save()

        # Act: two questions at $500 each use just what was given
        self.close()

        # Assert
        paid = sum(RoundMatch.objects.values_list("amount_usd", flat=True))
        self.assertEqual(paid, 1000)
        self.assertEqual(self.bank.get_available_balance(), 10_000)

    def test_unused_commitments_are_not_taken(self):
        # Arrange
        self.pool.question_share_cap = Decimal("0.25")
        self.pool.save()

        # Act
        data = self.preview().json()
        self.close()

        # Assert: two questions at $250 each use half of what was promised
        self.assertEqual(data["left_over_usd"], 500)
        self.assertEqual(self.bank.get_available_balance(), 10_000 - 654)
        self.assertEqual(self.partner.get_available_balance(), 10_000 - 436)

    def test_closed_questions_take_no_more_pledges(self):
        # Arrange
        self.close()
        self.add_balance(self.asker, 100)

        # Act / Assert
        self.sauna.refresh_from_db()
        self.assertEqual(self.sauna.status, Status.PAID)
        self.assertEqual(self.sauna.grant.status, Grant.CLOSED)
        with self.assertRaises(ValueError):
            QuestionService().give(self.asker, self.sauna.pot, Decimal(5), True)

    def test_next_round_opens_as_long_as_the_last(self):
        # Act
        data = self.close().json()

        # Assert
        self.assertEqual([r["status"] for r in data["rounds"]], ["PAID", "OPEN"])
        self.assertEqual(data["rounds"][0]["total_usd"], 1000)
        following = self.pool.rounds.get(number=2)
        self.assertEqual(following.opens_on, date(2027, 2, 16))
        self.assertEqual(following.closes_on, date(2027, 4, 2))
        self.assertEqual(data["round"]["total_usd"], 0)

    def test_a_planned_round_opens_next(self):
        # Arrange
        PoolRound.objects.create(
            topic_pool=self.pool,
            number=2,
            opens_on=date(2027, 3, 1),
            closes_on=date(2027, 5, 31),
        )

        # Act
        data = self.close().json()

        # Assert
        self.assertEqual(data["round"]["closes_on"], "2027-05-31")

    def test_questions_not_ready_roll_over_with_their_money(self):
        # Arrange
        waiting = self.make_question("magnesium", Status.GATHERING)
        self.give(waiting.pot, self.asker, 5)

        # Act
        self.close()

        # Assert
        waiting.refresh_from_db()
        self.assertEqual(waiting.rolled_over_from, 1)
        self.assertEqual(waiting.status, Status.GATHERING)
        self.assertEqual(self.held(waiting), 10)
        self.assertEqual(
            sorted((c.args[0], c.args[1]) for c in self.updates.call_args_list),
            [
                (self.sauna.id, Update.ROUND_PAID),
                (self.creatine.id, Update.ROUND_PAID),
                (waiting.id, Update.ROLLED_OVER),
            ],
        )

    def test_refuses_when_backing_changed_since_the_preview(self):
        # Arrange
        fingerprint = self.preview().json()["fingerprint"]
        self.give(self.creatine.pot, self.asker, 5)

        # Act
        response = self.close(fingerprint)

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertIn("changed", str(response.json()))
        self.assert_nothing_happened()

    def test_a_new_rsc_price_does_not_need_a_new_preview(self):
        # Arrange
        fingerprint = self.preview().json()["fingerprint"]

        # Act
        with patch(
            "topic_pool.services.pool_state.usd_per_rsc", return_value=Decimal("0.4")
        ):
            response = self.close(fingerprint)

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(RoundMatch.objects.get(question=self.sauna).amount_rsc, 2250)

    def test_refuses_before_the_closing_day_unless_told(self):
        # Act / Assert
        with patch("topic_pool.services.round_close_service.timezone") as clock:
            clock.now.return_value.date.return_value = date(2027, 2, 14)
            self.assertEqual(self.close(early=False).status_code, 400)
        self.assert_nothing_happened()

    def test_nothing_is_paid_when_a_giver_is_short(self):
        # Arrange
        self.add_balance(self.partner, -9_900, credits=False)

        # Act
        response = self.close()

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertIn("Partner", str(response.json()))
        self.assert_nothing_happened()

    def test_only_moderators_can_look_or_close(self):
        # Act / Assert
        self.assertEqual(self.preview(self.asker).status_code, 403)
        self.assertEqual(self.close("x", user=self.asker).status_code, 403)
        self.assert_nothing_happened()

    def test_a_round_is_paid_once(self):
        # Arrange
        fingerprint = self.preview().json()["fingerprint"]
        self.close(fingerprint)

        # Act / Assert
        self.assertEqual(self.close(fingerprint).status_code, 400)
        self.assertEqual(RoundMatch.objects.count(), 2)

    def test_a_round_without_ready_questions_takes_no_money(self):
        # Arrange
        PoolQuestion.objects.update(status=Status.GATHERING)

        # Act
        response = self.close()

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.bank.get_available_balance(), 10_000)
        self.round.refresh_from_db()
        self.assertEqual(self.round.total_usd, 0)

    def test_match_money_cannot_be_refunded_to_backers(self):
        # Arrange
        self.close()
        self.sauna.pot.refresh_from_db()

        # Act / Assert
        with self.assertRaisesRegex(ValueError, "match money"):
            FundingPoolRefundService().refund(self.sauna.pot, self.moderator)

    def test_uneven_commitments_add_up_to_what_is_needed(self):
        # Arrange
        self.round.commitments.all().delete()
        for usd in ("333.33", "333.33", "333.34"):
            self.commit(usd)

        # Act
        plan = RoundCloseService().plan(self.pool, self.moderator)

        # Assert
        self.assertEqual(
            sum(plan.commitments_rsc.values()), sum(plan.amounts_rsc.values())
        )

    def test_updates_say_what_the_question_got(self):
        # Arrange
        self.close()
        facts = next(
            c.args[2] for c in self.updates.call_args_list if c.args[0] == self.sauna.id
        )

        # Act
        subject, body = QuestionUpdateService._words(
            self.sauna, "Sauna?", Update.ROUND_PAID, facts
        )

        # Assert
        self.assertEqual(subject, "“Sauna?” got $900 from the pool")
        self.assertIn("10 people gave $100", body)
        self.assertIn("$1,000 for studies", body)


class CommitCommandTests(TopicPoolTestCase):
    def test_adds_money_to_the_open_round(self):
        # Act
        call_command(
            "commit_to_pool_round",
            "healthspan",
            "PARTNER|A partner|4500|mod@example.com",
            stdout=StringIO(),
        )

        # Assert
        self.assertEqual(self.round.commitments.get().amount_usd, 4500)

    def test_refuses_an_unknown_pool(self):
        # Act / Assert
        with self.assertRaises(CommandError):
            call_command("commit_to_pool_round", "nope", "PARTNER|x|1|mod@example.com")
