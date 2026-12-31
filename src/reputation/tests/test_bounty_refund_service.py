import json
from decimal import Decimal
from pathlib import Path
from unittest import TestCase

from reputation.services.bounty_refund_service import split_refund

# Refunds computed by the proven model in proofs/BountyRefund.lean
VECTORS = Path(__file__).parent / "data" / "bounty_refund_vectors.json"


def _rsc(units):
    return Decimal(units).scaleb(-10)


class BountyRefundServiceTests(TestCase):
    def test_split_refund_matches_the_proven_model(self):
        for case in json.loads(VECTORS.read_text()):
            with self.subTest(**case):
                # Arrange
                contributions = [
                    (user_id, _rsc(units)) for user_id, units in case["contributions"]
                ]

                # Act
                refunds = split_refund(_rsc(case["remaining"]), contributions)

                # Assert
                self.assertEqual(
                    refunds,
                    {user_id: _rsc(units) for user_id, units in case["refunds"]},
                )
