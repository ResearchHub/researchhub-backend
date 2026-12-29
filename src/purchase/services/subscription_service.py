import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import stripe
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from purchase.events import subscription_invoice_paid
from purchase.related_models.payment_model import Payment, PaymentPurpose
from purchase.related_models.subscription_model import StripeCustomer, Subscription
from purchase.services.payment_service import PaymentService
from user.models import User
from utils import locking

logger = logging.getLogger(__name__)

# Purposes a subscription can be sold for.
SUBSCRIPTION_PURPOSES = frozenset({PaymentPurpose.RECRUITING_PASS})

# Longer than the Stripe calls it covers can take with their retries.
_CHECKOUT_LOCK_SECONDS = 300


class AlreadySubscribedError(Exception):
    """The account already has a live subscription for the purpose."""


class CheckoutInProgressError(Exception):
    """A checkout for the account is being created, or cancelled, right now."""


class AccountClosedError(Exception):
    """The account was deleted, suspended or deactivated meanwhile."""


class NoStripeCustomerError(Exception):
    """The account has never started a subscription checkout."""


@contextmanager
def _account_lock(user_id: int) -> Iterator[None]:
    """Keep an account's checkouts, and ending them, from overlapping."""
    lock = locking.name(f"subscription-checkout:{user_id}")
    if not locking.acquire(lock, _CHECKOUT_LOCK_SECONDS):
        raise CheckoutInProgressError
    try:
        yield
    finally:
        locking.release(lock)


def _timestamp(value) -> datetime | None:
    return datetime.fromtimestamp(value, tz=UTC) if value else None


class SubscriptionService:
    """Monthly Stripe subscriptions.

    Stripe is the authority. Webhook payloads are only used for their ids: the
    object is then read from the API, whose version is pinned in settings, so
    neither the webhook endpoint's own API version nor late, repeated or
    reordered events can leave a wrong state behind.

    What Stripe returns is read through ``to_dict()``: from version 15 of its
    library the objects themselves are not dicts, and have no ``get``.

    ``client`` is the ``stripe`` module; ``payment_service`` records payments.
    """

    def __init__(self, client=stripe, payment_service: PaymentService | None = None):
        self._stripe = client
        self._payments = payment_service or PaymentService()

    # -- buying and managing -------------------------------------------------

    def create_checkout_session(
        self,
        *,
        user,
        purpose: str,
        amount: int,
        product_name: str,
        success_url: str,
        cancel_url: str,
    ) -> str | None:
        """The URL of a Stripe Checkout for a subscription of ``amount`` a month.

        An account has at most one live subscription per purpose. Its earlier
        unfinished checkouts are expired first, so that each is by then either
        unpayable or already a subscription, and then Stripe is asked, rather
        than our own rows, which a webhook may not have written yet.

        Raises ``AlreadySubscribedError``, ``AccountClosedError`` or
        ``CheckoutInProgressError``.
        """
        if purpose not in SUBSCRIPTION_PURPOSES:
            raise ValueError(f"No subscription is sold for {purpose}")
        with _account_lock(user.pk):
            self._require_open_account(user.pk)
            customer_id = self._customer_id(user)
            self._expire_open_checkouts(customer_id)
            if self._has_live_subscription(customer_id, purpose):
                raise AlreadySubscribedError
            metadata = {"user_id": str(user.pk), "purpose": str(purpose)}
            session = self._stripe.checkout.Session.create(
                mode="subscription",
                customer=customer_id,
                payment_method_types=["card"],
                line_items=[
                    {
                        "price_data": {
                            "currency": "usd",
                            "product_data": {"name": product_name},
                            "unit_amount": amount,
                            "recurring": {"interval": "month"},
                        },
                        "quantity": 1,
                    },
                ],
                success_url=success_url,
                cancel_url=cancel_url,
                metadata=metadata,
                # A session's own metadata is not copied to its subscription.
                subscription_data={"metadata": metadata},
            ).to_dict()
            return session.get("url")

    def create_portal_session(self, *, user, return_url: str) -> str | None:
        """The URL of Stripe's billing portal, where the account can cancel.

        Raises ``NoStripeCustomerError``.
        """
        customer = StripeCustomer.objects.filter(user=user).first()
        if customer is None:
            raise NoStripeCustomerError
        session = self._stripe.billing_portal.Session.create(
            customer=customer.external_customer_id, return_url=return_url
        ).to_dict()
        return session.get("url")

    # -- webhooks --------------------------------------------------------------

    def sync(self, subscription_id: str) -> Subscription | None:
        """Copy a subscription's state from Stripe; ``None`` when not ours.

        The state is read while its row is locked, so of two events handled at
        once the later writer also has the later state.
        """
        known = Subscription.objects.filter(
            external_subscription_id=subscription_id
        ).exists()
        if not known and not self._create(subscription_id):
            return None
        with transaction.atomic():
            subscription = Subscription.objects.select_for_update().get(
                external_subscription_id=subscription_id
            )
            remote = self._stripe.Subscription.retrieve(subscription_id).to_dict()
            just_ended = subscription.ended_at is None and remote.get("ended_at")
            self._copy(remote, subscription)
            if just_ended:
                # In this transaction, so that a failure is tried again.
                self._stop_collecting(subscription_id)
            subscription.save()
        return subscription

    def record_paid_invoice(self, invoice_id: str) -> Payment | None:
        """Record the payment of a subscription's invoice, and tell it once.

        ``subscription_invoice_paid`` is sent only when the payment is new, and
        inside the transaction that records it. Returns ``None`` for an invoice
        that is not for one of our subscriptions, or is not paid.
        """
        invoice = self._stripe.Invoice.retrieve(invoice_id).to_dict()
        subscription_id = invoice.get("subscription")
        if not subscription_id or invoice.get("status") != "paid":
            logger.info("Invoice %s is not a paid subscription invoice", invoice_id)
            return None
        subscription = self.sync(subscription_id)
        if subscription is None:
            return None
        if subscription.user_id is None:
            logger.error("Invoice %s was paid for a deleted account", invoice_id)
            return None
        paid_at = _timestamp((invoice.get("status_transitions") or {}).get("paid_at"))
        if paid_at and subscription.ended_at and paid_at > subscription.ended_at:
            # Its open invoices are voided, so this one was paid just before that.
            logger.error(
                "Invoice %s was paid after its subscription ended and needs a refund",
                invoice_id,
            )
        period = self._paid_period(invoice)
        with transaction.atomic():
            payment, created = self._payments.record_invoice_payment(
                invoice, user_id=subscription.user_id, purpose=subscription.purpose
            )
            if created and period is not None:
                subscription_invoice_paid.send(
                    sender=type(self),
                    payment=payment,
                    subscription=subscription,
                    period_start=period[0],
                    period_end=period[1],
                )
        return payment

    # -- ending ------------------------------------------------------------------

    def cancel_for_user(self, user_id: int) -> None:
        """End every subscription of a deleted account at once.

        Raises ``CheckoutInProgressError`` while a checkout is being created:
        it, and the customer it may be creating, would otherwise be missed. One
        that starts later finds the account closed.
        """
        with _account_lock(user_id):
            customer = StripeCustomer.objects.filter(user_id=user_id).first()
            if customer is None:
                return
            customer_id = customer.external_customer_id
            self._expire_open_checkouts(customer_id)
            # Stripe's list, not ours: a webhook may still be on its way.
            for subscription in self._live_subscriptions(customer_id):
                self._stripe.Subscription.cancel(subscription["id"])
                self.sync(subscription["id"])
            # Last, so that a failure above is tried again by the hourly task.
            customer.closed_at = timezone.now()
            customer.save(update_fields=["closed_at", "updated_date"])

    def stop_unwanted_renewals(self) -> None:
        """Stop charging accounts that cannot use what they pay for.

        A deleted account's subscription ends at once, in case ending it on
        deletion failed, and so do its open checkouts, which are no subscription
        yet. A suspended, deactivated or spam account's ends with the period it
        paid for, so that a reinstated account can resume it, or at once when
        that period is unpaid, since Stripe would go on retrying.
        """
        self._cancel_missed_deletions()
        blocked = (
            Q(user__is_active=False)
            | Q(user__is_suspended=True)
            | Q(user__probable_spammer=True)
        )
        deleted = Q(user__isnull=True) | Q(user__is_removed=True)
        for subscription in Subscription.objects.live().filter(blocked | deleted):
            gone = subscription.user is None or subscription.user.is_removed
            external_id = subscription.external_subscription_id
            try:
                current = self.sync(external_id)
                paid = current.status == Subscription.Status.ACTIVE
                if current.status not in Subscription.LIVE_STATUSES:
                    continue
                if not gone and paid and current.cancel_at_period_end:
                    continue
                if gone or not paid:
                    self._stripe.Subscription.cancel(external_id)
                else:
                    self._stripe.Subscription.modify(
                        external_id, cancel_at_period_end=True
                    )
                self.sync(external_id)
            except Exception:
                # One failure must not keep the rest from being stopped.
                logger.exception("Could not stop subscription %s", external_id)

    # -- internals ---------------------------------------------------------------

    def _cancel_missed_deletions(self) -> None:
        missed = StripeCustomer.objects.filter(
            user__is_removed=True, closed_at__isnull=True
        )
        for user_id in missed.values_list("user_id", flat=True):
            try:
                self.cancel_for_user(user_id)
            except Exception:
                # One failure must not keep the rest from being cancelled.
                logger.exception("Could not cancel for deleted user %s", user_id)

    @staticmethod
    def _require_open_account(user_id: int) -> None:
        # Read again: the request's own copy may be from before a deletion.
        if not User.objects.filter(
            pk=user_id, is_active=True, is_suspended=False, probable_spammer=False
        ).exists():
            raise AccountClosedError

    def _customer_id(self, user) -> str:
        customer = StripeCustomer.objects.filter(user=user).first()
        if customer is None:
            created = self._stripe.Customer.create(
                email=user.email,
                metadata={"user_id": str(user.pk)},
            )
            customer, _ = StripeCustomer.objects.get_or_create(
                user=user, defaults={"external_customer_id": created["id"]}
            )
        if customer.closed_at is not None:
            # The account was restored, and may be deleted again.
            customer.closed_at = None
            customer.save(update_fields=["closed_at", "updated_date"])
        return customer.external_customer_id

    def _live_subscriptions(self, customer_id: str) -> list[Any]:
        found = self._stripe.Subscription.list(
            customer=customer_id, status="all", limit=100
        ).to_dict()
        return [
            subscription
            for subscription in found["data"]
            if subscription["status"] in Subscription.LIVE_STATUSES
        ]

    def _has_live_subscription(self, customer_id: str, purpose: str) -> bool:
        return any(
            (subscription.get("metadata") or {}).get("purpose") == purpose
            for subscription in self._live_subscriptions(customer_id)
        )

    def _expire_open_checkouts(self, customer_id: str) -> None:
        sessions = self._stripe.checkout.Session.list(
            customer=customer_id, status="open", limit=100
        )
        for session in sessions["data"]:
            self._stripe.checkout.Session.expire(session["id"])

    def _create(self, subscription_id: str) -> bool:
        """Add the row of a subscription we sold; ``False`` when it is not one."""
        remote = self._stripe.Subscription.retrieve(subscription_id).to_dict()
        metadata = remote.get("metadata") or {}
        purpose, user_id = metadata.get("purpose"), metadata.get("user_id")
        if purpose not in SUBSCRIPTION_PURPOSES or not str(user_id).isdecimal():
            logger.info("Subscription %s is not one of ours", subscription_id)
            return False
        # A soft-deleted account keeps its subscription until it is cancelled.
        user = User.all_objects.filter(pk=int(user_id)).first()
        Subscription.objects.get_or_create(
            external_subscription_id=subscription_id,
            defaults={"user": user, "purpose": purpose, "status": remote["status"]},
        )
        return True

    def _stop_collecting(self, subscription_id: str) -> None:
        """Leave nothing to pay on a subscription that has ended.

        Ending one does not void its unpaid invoice, which could then still be
        paid for a period that gives no access.
        """
        for invoice in self._invoices(subscription_id, "draft"):
            # A subscription's draft can neither be voided nor deleted.
            self._stripe.Invoice.modify(invoice["id"], auto_advance=False)
        for invoice in self._invoices(subscription_id, "open"):
            self._stripe.Invoice.void_invoice(invoice["id"])

    def _invoices(self, subscription_id: str, status: str) -> list[Any]:
        return self._stripe.Invoice.list(
            subscription=subscription_id, status=status, limit=100
        )["data"]

    @staticmethod
    def _copy(remote, subscription: Subscription) -> None:
        subscription.status = remote["status"]
        # Stripe sets one or the other, depending on how it was cancelled.
        subscription.cancel_at_period_end = bool(
            remote.get("cancel_at_period_end") or remote.get("cancel_at")
        )
        subscription.current_period_end = _timestamp(remote.get("current_period_end"))
        subscription.ended_at = _timestamp(remote.get("ended_at"))

    @staticmethod
    def _paid_period(invoice) -> tuple[datetime, datetime] | None:
        """The period the invoice's subscription line covers.

        The invoice's own ``period_start`` and ``period_end`` are those of the
        period before it, so the line is what counts.
        """
        periods = [
            line["period"]
            for line in invoice["lines"]["data"]
            if line.get("type") == "subscription" and not line.get("proration")
        ]
        if not periods:
            logger.error("Invoice %s has no subscription line", invoice["id"])
            return None
        period = max(periods, key=lambda candidate: candidate["end"])
        return _timestamp(period["start"]), _timestamp(period["end"])
