from decimal import Decimal
from unittest import TestCase

from topic_pool.services.match import basis_of, split

NO_CAP = Decimal(1_000_000)


def weight(*pledges, cap=NO_CAP):
    return basis_of([Decimal(pledge) for pledge in pledges], cap).weight


class WeightTests(TestCase):
    def test_twenty_small_pledges_beat_one_large_one(self):
        # Act
        many = weight(*[5] * 20)
        one = weight(100)

        # Assert
        self.assertEqual(many, 1900)
        self.assertEqual(one, 0)

    def test_lone_backer_never_weighs_less_than_nothing(self):
        # Act / Assert: the square root of 7 is not exact
        self.assertEqual(weight(7), 0)

    def test_only_the_capped_part_of_a_pledge_counts(self):
        # Act / Assert
        self.assertEqual(
            weight(10_000, 100, cap=Decimal(100)), weight(100, 100, cap=NO_CAP)
        )

    def test_no_pledges_weigh_nothing(self):
        # Act / Assert
        self.assertEqual(weight(), 0)


class SplitTests(TestCase):
    def test_splits_in_proportion_to_weights(self):
        # Act
        amounts = split(
            Decimal(1000), {"a": Decimal(3), "b": Decimal(1)}, share_cap=Decimal(1)
        )

        # Assert
        self.assertEqual(amounts, {"a": Decimal(750), "b": Decimal(250)})

    def test_what_a_capped_question_cannot_take_goes_to_the_others(self):
        # Arrange
        weights = {"a": Decimal(80), "b": Decimal(10), "c": Decimal(10)}

        # Act
        amounts = split(Decimal(1000), weights, share_cap=Decimal("0.4"))

        # Assert
        self.assertEqual(amounts, {"a": 400, "b": 300, "c": 300})

    def test_sharing_out_the_rest_can_cap_another_question(self):
        # Arrange
        weights = {"a": Decimal(80), "b": Decimal(15), "c": Decimal(5)}

        # Act
        amounts = split(Decimal(1000), weights, share_cap=Decimal("0.4"))

        # Assert
        self.assertEqual(amounts, {"a": 400, "b": 400, "c": 200})

    def test_money_is_left_over_when_every_question_is_capped(self):
        # Act
        amounts = split(
            Decimal(1000), {"a": Decimal(1), "b": Decimal(9)}, Decimal("0.25")
        )

        # Assert
        self.assertEqual(amounts, {"a": 250, "b": 250})

    def test_never_splits_more_than_there_is(self):
        # Arrange
        weights = {key: Decimal(1) for key in range(7)}

        # Act
        amounts = split(Decimal(100), weights, share_cap=Decimal(1))

        # Assert
        self.assertEqual(set(amounts.values()), {Decimal("14.28")})
        self.assertLessEqual(sum(amounts.values()), 100)

    def test_questions_without_weight_get_nothing(self):
        # Act / Assert
        self.assertEqual(split(Decimal(100), {"a": Decimal(0)}, Decimal(1)), {"a": 0})
        self.assertEqual(split(Decimal(100), {}, Decimal(1)), {})
