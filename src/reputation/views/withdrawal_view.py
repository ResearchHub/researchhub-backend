import decimal
import logging
import os
from datetime import UTC, datetime, timedelta
from functools import partial

import humanize
from dj_rest_auth.mfa.totp import TOTP
from dj_rest_auth.mfa.utils import is_mfa_enabled
from django.conf import settings
from django.contrib.admin.models import LogEntry
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import cache_page
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from analytics.tasks import track_revenue_event
from ethereum.lib import normalize_ethereum_address
from purchase.models import Balance
from reputation.lib import (
    WITHDRAWAL_MINIMUM,
    calculate_transaction_fee,
    dispatch_withdrawal_broadcast,
    get_hotwallet_rsc_balance,
)
from reputation.models import Withdrawal
from reputation.permissions import AllowWithdrawalIfNotSuspecious
from reputation.related_models.paid_status_mixin import PaidStatusModelMixin
from reputation.serializers import WithdrawalSerializer
from reputation.tasks import send_withdrawal_email
from user.related_models.user_model import User
from user.related_models.user_verification_model import UserVerification
from user.serializers import UserSerializer
from user.services.risk_score_service import RiskScoreService
from utils.permissions import CreateOrReadOnly, CreateOrUpdateIfAllowed, UserNotSpammer

NETWORKS = {
    "ETHEREUM": {
        "provider_url": settings.WEB3_PROVIDER_URL,
        "token_address": settings.WEB3_RSC_ADDRESS,
    },
    "BASE": {
        "provider_url": os.environ.get(
            "WEB3_BASE_PROVIDER_URL", "https://sepolia.base.org"
        ),
        "token_address": os.environ.get(
            "WEB3_BASE_RSC_ADDRESS", settings.WEB3_RSC_ADDRESS
        ),
    },
}

logger = logging.getLogger(__name__)


class WithdrawalViewSet(viewsets.ModelViewSet):
    queryset = Withdrawal.objects.all()
    serializer_class = WithdrawalSerializer
    permission_classes = [
        IsAuthenticated,
        CreateOrReadOnly,
        CreateOrUpdateIfAllowed,
        UserNotSpammer,
        AllowWithdrawalIfNotSuspecious,
    ]

    def get_queryset(self):
        user = self.request.user
        if user.is_staff:
            return Withdrawal.objects.all()
        else:
            return Withdrawal.objects.filter(user=user)

    def create(self, request):
        amount = decimal.Decimal(request.data["amount"])
        to_address = request.data.get("to_address")
        user = request.user

        if LogEntry.objects.filter(
            object_repr="WITHDRAWAL_SWITCH", action_flag=3
        ).exists():
            logger.info(
                f"Withdrawals suspended; request blocked for user {user.id} "
                f"(amount: {amount}, to_address: {to_address})"
            )
            return Response(
                "Withdrawals are suspended for the time being. "
                "Please be patient as we work to turn withdrawals back on",
                status=400,
            )

        network = request.data.get("network", "ETHEREUM").upper()
        if network not in NETWORKS:
            return Response(
                "Invalid network. Please choose either 'BASE' or 'ETHEREUM'", status=400
            )

        try:
            to_address = normalize_ethereum_address(to_address)
        except ValueError:
            return Response("Invalid Ethereum address", status=400)

        if mfa_error := self._check_mfa(user, request):
            return Response(mfa_error, status=400)

        transaction_fee = self.calculate_transaction_fee(network)

        if message := self._check_withdrawal_allowed(user, amount, to_address):
            logger.error(f"Invalid withdrawal: {message}")
            return Response(message, status=400)

        # Kept outside the user lock below because it makes RPC calls.
        try:
            valid, message = self._check_hotwallet_balance(amount, network)
        except Exception:
            logger.exception("Failed to check hotwallet balance for user %s", user.id)
            return Response("Failed to create withdrawal", status=400)
        if not valid:
            logger.error(f"Invalid withdrawal: {message}")
            return Response(message, status=400)

        try:
            with transaction.atomic():
                # Lock the user record to prevent race conditions during withdrawal
                user = User.objects.select_for_update().get(id=user.id)

                # Re-check under the lock: a concurrent request may have
                # committed a withdrawal since the check above.
                if message := self._check_withdrawal_allowed(user, amount, to_address):
                    logger.error(f"Invalid withdrawal: {message}")
                    return Response(message, status=400)

                valid, message, amount = self._check_withdrawal_amount(
                    amount, transaction_fee, user
                )

                if not valid:
                    return Response(message, status=400)

                withdrawal = Withdrawal.objects.create(
                    user=user,
                    token_address=NETWORKS[network]["token_address"],
                    from_address=settings.WEB3_WALLET_ADDRESS,
                    to_address=to_address,
                    amount=amount,
                    fee=transaction_fee,
                    network=network,
                    paid_status=PaidStatusModelMixin.INITIATED,
                )

                self._prepare_withdrawal(withdrawal, amount, transaction_fee)
                dispatch_withdrawal_broadcast(withdrawal.id)
                transaction.on_commit(
                    partial(
                        send_withdrawal_email.delay,
                        withdrawal.id,
                        PaidStatusModelMixin.INITIATED,
                    ),
                    robust=True,
                )
        except Exception:
            logger.exception("Failed to create withdrawal for user %s", user.id)
            return Response("Failed to create withdrawal", status=400)

        # The withdrawal is committed, so a tracking failure must not fail
        # the request.
        try:
            # Track in Amplitude
            track_revenue_event.apply_async(
                (
                    user.id,
                    "WITHDRAWAL_FEE",
                    str(transaction_fee),
                    None,
                    "ON_CHAIN",
                ),
                priority=1,
            )
        except Exception:
            logger.exception("Failed to track withdrawal fee for user %s", user.id)

        serialized = WithdrawalSerializer(withdrawal)
        return Response(serialized.data, status=201)

    def _check_withdrawal_allowed(self, user, amount, to_address):
        """
        Returns an error message if the user may not withdraw right now.
        """
        pending_tx = Withdrawal.objects.filter(
            user=user,
            paid_status__in=[
                PaidStatusModelMixin.INITIATED,
                PaidStatusModelMixin.PENDING,
            ],
        )

        if pending_tx.exists():
            return (
                "Please wait for your previous withdrawal to finish "
                "before starting another one."
            )

        if not self._can_withdraw(user):
            return (
                "Your account is not eligible to withdraw yet. "
                "Please verify your identity to withdraw."
            )

        valid, message = self._check_meets_withdrawal_minimum(amount)
        if valid:
            valid, message = self._check_withdrawal_interval(user, to_address)
        if valid:
            valid, message = self._check_withdrawal_time_limit(to_address, user)

        return None if valid else message

    def _check_mfa(self, user, request) -> str | None:
        """
        When MFA is enabled by the user, validate the given MFA code from the request.
        Returns an error message if invalid, or None if MFA passes (or is disabled).
        """
        if not is_mfa_enabled(user):
            return None

        code = (request.data.get("mfa_code") or "").strip()
        if not code:
            return "Authenticator code is required for withdrawals"

        if not TOTP.validate_code(user, code):
            return "Invalid authenticator code"

        return None

    def _can_withdraw(self, user: User) -> bool:
        if RiskScoreService().is_trusted(user):
            return True

        # ...or if the user's identity has been verified
        user_verification = UserVerification.objects.filter(user=user).first()
        if not user_verification:
            return False

        return user_verification.is_verified

    def _min_time_between_withdrawals(self, user: User) -> timedelta:
        user_verification = UserVerification.objects.filter(user=user).first()
        if user_verification and user_verification.is_verified:
            # Verified users can withdraw every 24 hours
            return timedelta(days=1)

        return timedelta(weeks=2)

    def _min_time_between_withdrawals_message(self, user: User) -> str:
        user_verification = UserVerification.objects.filter(user=user).first()
        if user_verification and user_verification.is_verified:
            # Verified users can withdraw every 24 hours
            return "You're limited to 1 withdrawal a day."

        return "You're limited to 1 withdrawal every 2 weeks."

    def list(self, request):
        # TODO: Do we really need the user on this list? Can we make some
        # changes on the frontend so that we don't need to pass the user here?
        resp = super().list(request)
        resp.data["user"] = UserSerializer(
            request.user, context={"user": request.user}
        ).data
        return resp

    def calculate_transaction_fee(self, network="ETHEREUM"):
        """
        Calculate the transaction fee based on the network.
        Base network typically has lower fees than Ethereum.
        """
        return calculate_transaction_fee(network)

    # 5 minute cache
    @method_decorator(cache_page(60 * 5))
    @action(detail=False, methods=["get"], permission_classes=[])
    def transaction_fee(self, request):
        network = request.GET.get("network", "ETHEREUM").upper()
        fee = self.calculate_transaction_fee(network)

        return Response(fee, status=200)

    def _create_balance_record(self, withdrawal, amount):
        source_type = ContentType.objects.get_for_model(withdrawal)
        balance_record = Balance.objects.create(
            user=withdrawal.user,
            content_type=source_type,
            object_id=withdrawal.id,
            amount=f"{-amount}",
        )
        return balance_record

    def _prepare_withdrawal(self, withdrawal, amount, fee):
        self._create_balance_record(withdrawal, amount + fee)

    def _check_withdrawal_time_limit(self, to_address, user):
        last_withdrawal_address = (
            Withdrawal.objects.filter(
                Q(paid_status="PAID")
                | Q(paid_status="PENDING")
                | Q(paid_status="INITIATED"),
                to_address__iexact=to_address,
            )
            .order_by("id")
            .last()
        )
        last_withdrawal_user = (
            Withdrawal.objects.filter(
                Q(paid_status="PAID")
                | Q(paid_status="PENDING")
                | Q(paid_status="INITIATED"),
                user=user,
            )
            .order_by("id")
            .last()
        )
        now = datetime.now(UTC)
        if last_withdrawal_address:
            address_timedelta = now - last_withdrawal_address.created_date
        else:
            address_timedelta = now - user.created_date

        if last_withdrawal_user:
            user_timedelta = now - last_withdrawal_user.created_date
        else:
            user_timedelta = now - user.created_date

        user_two_weeks_delta = now - user.created_date

        user_verification = UserVerification.objects.filter(user=user).first()
        is_user_verified = user_verification and user_verification.is_verified

        if user_two_weeks_delta < timedelta(days=14) and not is_user_verified:
            message = "You're account is new, please wait 2 weeks before withdrawing."
            return (False, message)

        min_time_between_withdrawals = self._min_time_between_withdrawals(user)

        if (
            address_timedelta < min_time_between_withdrawals
            or user_timedelta < min_time_between_withdrawals
        ):
            message = self._min_time_between_withdrawals_message(user)
            return (False, message)

        return (True, None)

    def _check_meets_withdrawal_minimum(self, requested_amount):
        """
        Reject withdrawals below the platform minimum (WITHDRAWAL_MINIMUM).
        """
        if requested_amount >= WITHDRAWAL_MINIMUM:
            return (True, None)

        if requested_amount == 0:
            message = "Withdrawal amount must be greater than zero"
        else:
            message = (
                f"Withdrawal amount {requested_amount} is below the withdrawal"
                f" minimum of {WITHDRAWAL_MINIMUM}"
            )
        return (False, message)

    def _check_agreed_to_terms(self, user, request):
        agreed = user.agreed_to_terms
        if not agreed:
            agreed = request.data.get("agreed_to_terms", False)
        if agreed == "true" or agreed is True:
            user.agreed_to_terms = True
            user.save()
            return (True, None)
        return (False, "User has not agreed to terms")

    def _check_withdrawal_interval(self, user, to_address):
        """
        Returns True is the user's last withdrawal was more than 2 weeks ago.
        """
        last_withdrawal_tx = (
            Withdrawal.objects.filter(
                Q(paid_status="PAID")
                | Q(paid_status="PENDING")
                | Q(paid_status="INITIATED"),
                to_address__iexact=to_address,
            )
            .order_by("id")
            .last()
        )
        if user.withdrawals.count() > 0 or last_withdrawal_tx:
            time_ago = timezone.now() - self._min_time_between_withdrawals(user)
            minutes_ago = timezone.now() - timedelta(minutes=10)
            last_withdrawal = user.withdrawals.order_by("id").last()
            valid = True
            if last_withdrawal:
                valid = last_withdrawal.created_date < minutes_ago

            if valid:
                last_withdrawal = (
                    user.withdrawals.filter(
                        Q(paid_status="PAID")
                        | Q(paid_status="PENDING")
                        | Q(paid_status="INITIATED")
                    )
                    .order_by("id")
                    .last()
                )
                if not last_withdrawal:
                    return (True, None)
                valid = last_withdrawal.created_date < time_ago
                last_withdrawal_tx_valid = True

                if last_withdrawal_tx:
                    last_withdrawal_tx_valid = (
                        last_withdrawal_tx.created_date < time_ago
                    )

                if valid and last_withdrawal_tx_valid:
                    return (True, None)

                time_since_withdrawal = last_withdrawal.created_date - time_ago
                remaining_time = humanize.naturaldelta(time_since_withdrawal)
                return (
                    False,
                    f"The next time you're able to withdraw is in {remaining_time}",
                )
            else:
                time_since_withdrawal = last_withdrawal.created_date - minutes_ago
                remaining_time = humanize.naturaldelta(time_since_withdrawal)
                return (
                    False,
                    f"The next time you're able to withdraw is in {remaining_time}",
                )

        return (True, None)

    def _check_withdrawal_amount(self, amount, transaction_fee, user):
        if transaction_fee < 0:
            return (False, "Transaction fee can't be negative", None)

        net_amount = amount - transaction_fee
        if net_amount <= 0:
            return (False, "Invalid withdrawal", None)

        # The ledger debit includes both the amount sent and the transaction
        # fee, so validate the full debit rather than only the net transfer.
        if user and user.get_available_balance() < amount:
            return (False, "You do not have enough RSC to make this withdrawal", None)

        return True, None, net_amount

    def _check_hotwallet_balance(
        self, amount, network="ETHEREUM"
    ) -> tuple[bool, str | None]:
        if network == "ETHEREUM":
            rsc_balance_eth = get_hotwallet_rsc_balance()
        else:
            rsc_balance_eth = get_hotwallet_rsc_balance(network="BASE")

        if rsc_balance_eth < amount:
            return (False, "Hotwallet balance is lower than the withdrawal amount")
        return (True, None)
