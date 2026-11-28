from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from purchase.models import Balance
from reputation.models import (
    Distribution,
    StakingGlobalSnapshot,
    StakingUserSnapshot,
    StakingYieldPrepayment,
    StakingYieldRecord,
)
from reputation.services.staking_yield_prepayment_service import (
    StakingYieldPrepaymentError,
    StakingYieldPrepaymentService,
)
from reputation.services.staking_yield_service import StakingYieldService
from reputation.tests.helpers import create_deposit
from user.tests.helpers import create_random_default_user


class StakingYieldPrepaymentTestBase(TestCase):
    def setUp(self):
        self.release_date = datetime.now(UTC).date() - timedelta(days=10)
        patcher = patch(
            "reputation.services.staking_yield_service.STAKING_RELEASE_DATE",
            self.release_date,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        self.today = datetime.now(UTC).date()
        self.user = create_random_default_user("prepaid-staker")
        self.user.is_staking_opted_in = True
        self.user.staking_opted_in_date = datetime.now(UTC)
        self.user.save()
        create_deposit(self.user, amount="10000")

    def _snapshot_for(self, accrual_date, weighted_stake=Decimal(10000), total=None):
        global_snapshot = StakingGlobalSnapshot.objects.create(
            accrual_date=accrual_date,
            circulating_supply=Decimal(215052673),
            total_staked=total or weighted_stake,
            total_weighted_stake=total or weighted_stake,
        )
        user_snapshot = StakingUserSnapshot.objects.create(
            global_snapshot=global_snapshot,
            user=self.user,
            stake_amount=weighted_stake,
            multiplier=Decimal(1),
            weighted_stake=weighted_stake,
        )
        return user_snapshot

    def _daily_yield(self, accrual_date):
        # The test user holds the whole pool, so earns the full emission.
        return StakingYieldService.compute_total_daily_emission(accrual_date)

    def _prepay(self, amount):
        return StakingYieldPrepaymentService.create_prepayment(
            self.user, Decimal(amount)
        )


class CreatePrepaymentTest(StakingYieldPrepaymentTestBase):
    def test_pays_amount_as_locked_funding_credit(self):
        # Act
        prepayment = self._prepay("500")

        # Assert
        self.assertEqual(prepayment.amount, Decimal(500))
        self.assertEqual(prepayment.remaining_amount, Decimal(500))
        self.assertEqual(prepayment.distribution.distribution_type, "STAKING_YIELD")
        self.assertEqual(
            prepayment.distribution.distributed_status, Distribution.DISTRIBUTED
        )
        balance = Balance.objects.get(
            user=self.user, object_id=prepayment.distribution_id
        )
        self.assertEqual(Decimal(balance.amount), Decimal(500))
        self.assertTrue(balance.is_locked)
        self.assertEqual(balance.lock_type, Balance.LockType.FUNDING_CREDIT)

    def test_refuses_while_previous_prepayment_is_unused(self):
        # Arrange
        self._prepay("500")

        # Act / Assert
        with self.assertRaises(StakingYieldPrepaymentError):
            self._prepay("100")
        self.assertEqual(StakingYieldPrepayment.objects.count(), 1)

    def test_allows_new_prepayment_once_previous_is_used_up(self):
        # Arrange
        first = self._prepay("500")
        first.remaining_amount = Decimal(0)
        first.save()

        # Act
        second = self._prepay("100")

        # Assert
        self.assertEqual(second.remaining_amount, Decimal(100))

    def test_refuses_user_not_opted_in(self):
        # Arrange
        self.user.is_staking_opted_in = False
        self.user.save(update_fields=["is_staking_opted_in"])

        # Act / Assert
        with self.assertRaises(StakingYieldPrepaymentError):
            self._prepay("500")
        self.assertFalse(StakingYieldPrepayment.objects.exists())
        self.assertFalse(Distribution.objects.filter(recipient=self.user).exists())

    def test_refuses_non_positive_amount(self):
        # Act / Assert
        with self.assertRaises(StakingYieldPrepaymentError):
            self._prepay("0")


class DistributeYieldWithPrepaymentTest(StakingYieldPrepaymentTestBase):
    def setUp(self):
        super().setUp()
        self.accrual_date = self.today - timedelta(days=1)
        self.user_snapshot = self._snapshot_for(self.accrual_date)
        self.daily_yield = self._daily_yield(self.accrual_date)

    def _staking_yield_distributions(self):
        return Distribution.objects.filter(
            recipient=self.user, distribution_type="STAKING_YIELD"
        )

    def test_prepayment_covers_day_and_nothing_is_paid(self):
        # Arrange
        prepayment = self._prepay(self.daily_yield * 3)

        # Act
        paid = StakingYieldService.distribute_yield(self.accrual_date)

        # Assert
        self.assertEqual(paid, 0)
        record = StakingYieldRecord.objects.get(user_snapshot=self.user_snapshot)
        self.assertEqual(record.yield_amount, self.daily_yield)
        self.assertEqual(record.prepayment, prepayment)
        self.assertEqual(record.prepaid_amount, self.daily_yield)
        self.assertIsNone(record.distribution)
        prepayment.refresh_from_db()
        self.assertEqual(prepayment.remaining_amount, self.daily_yield * 2)
        # Only the prepayment's own distribution exists.
        self.assertEqual(self._staking_yield_distributions().count(), 1)

    def test_pays_the_part_of_the_day_the_prepayment_does_not_cover(self):
        # Arrange
        leftover = Decimal("1.5")
        prepayment = self._prepay(self.daily_yield - leftover)

        # Act
        StakingYieldService.distribute_yield(self.accrual_date)

        # Assert
        record = StakingYieldRecord.objects.get(user_snapshot=self.user_snapshot)
        self.assertEqual(record.prepaid_amount, self.daily_yield - leftover)
        self.assertEqual(record.distribution.amount, leftover)
        prepayment.refresh_from_db()
        self.assertEqual(prepayment.remaining_amount, Decimal(0))

    def test_rerun_does_not_draw_down_twice(self):
        # Arrange
        prepayment = self._prepay(self.daily_yield * 3)

        # Act
        StakingYieldService.distribute_yield(self.accrual_date)
        StakingYieldService.distribute_yield(self.accrual_date)

        # Assert
        prepayment.refresh_from_db()
        self.assertEqual(prepayment.remaining_amount, self.daily_yield * 2)
        self.assertEqual(StakingYieldRecord.objects.count(), 1)

    def test_normal_payouts_resume_once_prepayment_is_used_up(self):
        # Arrange
        prepayment = self._prepay(self.daily_yield)
        next_date = self.today
        next_snapshot = self._snapshot_for(next_date)

        # Act
        StakingYieldService.distribute_yield(self.accrual_date)
        StakingYieldService.distribute_yield(next_date)

        # Assert
        covered = StakingYieldRecord.objects.get(user_snapshot=self.user_snapshot)
        self.assertEqual(covered.prepayment, prepayment)
        self.assertIsNone(covered.distribution)
        resumed = StakingYieldRecord.objects.get(user_snapshot=next_snapshot)
        self.assertIsNone(resumed.prepayment)
        self.assertEqual(resumed.prepaid_amount, Decimal(0))
        self.assertEqual(resumed.distribution.amount, self._daily_yield(next_date))

    def test_drawdown_rolls_back_if_yield_record_save_fails(self):
        # Arrange
        prepayment = self._prepay(self.daily_yield * 3)

        # Act
        with (
            patch.object(
                StakingYieldRecord,
                "save",
                autospec=True,
                side_effect=RuntimeError("save failed"),
            ),
            self.assertRaises(RuntimeError),
        ):
            StakingYieldService.distribute_yield(self.accrual_date)

        # Assert
        prepayment.refresh_from_db()
        self.assertEqual(prepayment.remaining_amount, self.daily_yield * 3)

    def test_other_users_are_paid_normally(self):
        # Arrange
        self._prepay(self.daily_yield * 3)
        other = create_random_default_user("unprepaid-staker")
        other_snapshot = StakingUserSnapshot.objects.create(
            global_snapshot=self.user_snapshot.global_snapshot,
            user=other,
            stake_amount=Decimal(10000),
            multiplier=Decimal(1),
            weighted_stake=Decimal(10000),
        )

        # Act
        StakingYieldService.distribute_yield(self.accrual_date)

        # Assert
        record = StakingYieldRecord.objects.get(user_snapshot=other_snapshot)
        self.assertIsNone(record.prepayment)
        self.assertIsNotNone(record.distribution)
        self.assertEqual(record.distribution.amount, record.yield_amount)


class EstimateYieldTest(StakingYieldPrepaymentTestBase):
    def test_sole_staker_earns_full_emission_each_day(self):
        # Arrange
        self._snapshot_for(self.today - timedelta(days=1))
        expected = sum(
            self._daily_yield(self.today + timedelta(days=offset))
            for offset in range(5)
        )

        # Act
        estimate = StakingYieldPrepaymentService.estimate_yield(self.user, 5)

        # Assert
        self.assertEqual(estimate, expected)

    def test_uses_share_of_the_rest_of_the_pool(self):
        # Arrange: the user holds 10k of a 40k pool.
        self._snapshot_for(
            self.today - timedelta(days=1),
            weighted_stake=Decimal(10000),
            total=Decimal(40000),
        )
        expected = sum(
            StakingYieldService.compute_daily_yield_from_pool_share(
                Decimal(10000),
                Decimal(40000),
                self.today + timedelta(days=offset),
            )
            for offset in range(5)
        )

        # Act
        estimate = StakingYieldPrepaymentService.estimate_yield(self.user, 5)

        # Assert
        self.assertEqual(estimate, expected)

    def test_counts_a_user_missing_from_the_latest_snapshot(self):
        # Arrange: a 30k pool the new user is not in yet.
        StakingGlobalSnapshot.objects.create(
            accrual_date=self.today - timedelta(days=1),
            circulating_supply=Decimal(215052673),
            total_staked=Decimal(30000),
            total_weighted_stake=Decimal(30000),
        )
        expected = StakingYieldService.compute_daily_yield_from_pool_share(
            Decimal(10000), Decimal(40000), self.today
        )

        # Act
        estimate = StakingYieldPrepaymentService.estimate_yield(self.user, 1)

        # Assert
        self.assertEqual(estimate, expected)

    def test_steps_multiplier_up_after_30_days(self):
        # Arrange
        self._snapshot_for(
            self.today - timedelta(days=1),
            weighted_stake=Decimal(10000),
            total=Decimal(40000),
        )
        day_29 = self.today + timedelta(days=29)
        day_30 = self.today + timedelta(days=30)

        # Act
        through_29 = StakingYieldPrepaymentService.estimate_yield(self.user, 30)
        through_30 = StakingYieldPrepaymentService.estimate_yield(self.user, 31)

        # Assert: day 30 earns at the 1.05x multiplier.
        self.assertEqual(
            through_30 - through_29,
            StakingYieldService.compute_daily_yield_from_pool_share(
                Decimal(10500), Decimal(40500), day_30
            ),
        )
        self.assertLess(
            StakingYieldService.compute_daily_yield_from_pool_share(
                Decimal(10000), Decimal(40000), day_29
            ),
            through_30 - through_29,
        )

    def test_refuses_without_any_snapshot(self):
        # Act / Assert
        with self.assertRaises(StakingYieldPrepaymentError):
            StakingYieldPrepaymentService.estimate_yield(self.user, 90)


class PrepayStakingYieldCommandTest(StakingYieldPrepaymentTestBase):
    def setUp(self):
        super().setUp()
        self._snapshot_for(self.today - timedelta(days=1))

    def test_dry_run_pays_nothing(self):
        # Act
        out = StringIO()
        call_command("prepay_staking_yield", "--user-id", str(self.user.pk), stdout=out)

        # Assert
        self.assertIn("Dry run", out.getvalue())
        self.assertFalse(StakingYieldPrepayment.objects.exists())

    def test_confirm_prepays_the_estimate(self):
        # Arrange
        expected = StakingYieldPrepaymentService.estimate_yield(self.user, 90)

        # Act
        call_command(
            "prepay_staking_yield",
            "--user-id",
            str(self.user.pk),
            "--confirm",
            stdout=StringIO(),
        )

        # Assert
        prepayment = StakingYieldPrepayment.objects.get(user=self.user)
        self.assertEqual(prepayment.amount, expected)

    def test_confirm_with_amount_prepays_that_amount(self):
        # Act
        call_command(
            "prepay_staking_yield",
            "--user-id",
            str(self.user.pk),
            "--amount",
            "123.45",
            "--confirm",
            stdout=StringIO(),
        )

        # Assert
        prepayment = StakingYieldPrepayment.objects.get(user=self.user)
        self.assertEqual(prepayment.amount, Decimal("123.45"))

    def test_unknown_user_errors(self):
        # Act / Assert
        with self.assertRaises(CommandError):
            call_command(
                "prepay_staking_yield", "--user-id", "999999", stdout=StringIO()
            )
