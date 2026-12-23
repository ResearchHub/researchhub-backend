from datetime import date
from decimal import Decimal
from io import StringIO

from django.core.management import CommandError, call_command

from purchase.models import Grant
from topic_pool.models import TopicPool
from topic_pool.tests.helpers import TopicPoolTestCase


class CreateTopicPoolTests(TopicPoolTestCase):
    def run_command(self, *extra):
        call_command(
            "create_topic_pool",
            "mind",
            "Mind",
            "--opens=2027-01-04",
            "--closes=2027-02-15",
            *extra,
            stdout=StringIO(),
        )

    def test_opens_a_hidden_pool_with_a_round_and_commitments(self):
        # Act
        self.run_command(
            "--commit=RESEARCHHUB|ResearchHub|3000|bank@researchhub.com",
            "--commit=PARTNER|A partner|4500.50|mod@example.com",
        )

        # Assert
        pool = TopicPool.objects.get(slug="mind")
        pool_round = pool.rounds.get()
        self.assertFalse(pool.is_public)
        self.assertEqual(pool.grant.kind, Grant.Kind.TOPIC_POOL)
        self.assertEqual(pool.pot.amount_holding, 0)
        self.assertEqual(pool_round.closes_on, date(2027, 2, 15))
        self.assertEqual(
            list(
                pool_round.commitments.order_by("id").values_list("amount_usd", "giver")
            ),
            [
                (Decimal("3000.00"), self.bank.id),
                (Decimal("4500.50"), self.moderator.id),
            ],
        )

    def test_a_bad_commitment_creates_nothing(self):
        # Act / Assert
        for commitment in (
            "nonsense",
            "GIFT|x|5|mod@example.com",
            "PARTNER|x|5|no@x.y",
        ):
            with self.subTest(commitment), self.assertRaises(CommandError):
                self.run_command(f"--commit={commitment}")
        self.assertFalse(TopicPool.objects.filter(slug="mind").exists())
