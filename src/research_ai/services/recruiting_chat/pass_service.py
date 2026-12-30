"""The Scientist Finder pass: a monthly subscription for extended use.

- **Buying** goes through the purchase app's Stripe Checkout
  (``create_checkout``); an account has at most one live subscription. Each
  time Stripe reports an invoice paid, the first and every renewal, the
  purchase app records the ``Payment`` once and sends
  ``subscription_invoice_paid`` inside that transaction; ``grant_for_invoice``
  (wired in ``research_ai.signals``) then adds a ``RecruitingPass`` with the
  dates that invoice paid for. A payment has at most one pass (a unique link),
  so a repeated event grants nothing more, and a grant that fails rolls the
  payment back for Stripe to retry.
- **Managing** goes through Stripe's billing portal (``create_portal``):
  cancelling, the card, invoices. A cancelled subscription runs to the end of
  the period already paid for.
- **Granting by hand**: ``grant_manual`` adds ``MANUAL_PASS_DAYS`` from where
  the account's current cover ends (``active_until``). For someone without an
  account yet, ``invite`` leaves a ``RecruitingPassInvite`` that
  ``claim_invites`` turns into a hand grant once an account has that email
  verified (wired in ``research_ai.signals``). ``grant_for_one_off`` does
  the same for a checkout paid from before passes were subscriptions.
- **Effect**: while a pass gives access the account resolves to the
  ``invited`` Research AI tier (``resolve_ai_tier``). Nothing runs when it
  lapses; resolution simply stops finding it.
- **Extended** (``is_extended``) is the one notion that gates the paid
  recruiting features: the resolved tier is ``invited`` or ``privileged``,
  however the account got there (a pass, a hand grant, staff).

The price a month is ``PASS_PRICE_USD``. A subscription keeps the price it was
bought at.
"""

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from purchase.related_models.payment_model import Payment, PaymentPurpose
from purchase.related_models.subscription_model import Subscription
from purchase.services.subscription_service import (
    AlreadySubscribedError,
    NoStripeCustomerError,
    SubscriptionService,
)
from research_ai.models import RecruitingPass, RecruitingPassInvite
from research_ai.services.usage_budget import resolve_ai_tier
from research_ai.services.usage_budget.config import EXTENDED_TIERS

logger = logging.getLogger(__name__)

PASS_PRICE_USD = 50
PASS_PRICE_CENTS = PASS_PRICE_USD * 100
PASS_INTERVAL = "month"
PASS_PRODUCT_NAME = "Scientist Finder by ResearchHub pass (monthly)"
MANUAL_PASS_DAYS = 30
ONE_OFF_PASS_DAYS = 30

DEFAULT_RETURN_PATH = "/recruiting/search"
_RETURN_PREFIX = "/recruiting/"
_MAX_RETURN_PATH_CHARS = 500

# Refusal and failure codes the REST API returns (``code`` in the body).
PASS_REQUIRED_CODE = "recruiting_pass_required"
PASS_REQUIRED_DETAIL = "Email lookup comes with the Scientist Finder pass."
CHECKOUT_FAILED_CODE = "recruiting_checkout_failed"
CHECKOUT_FAILED_DETAIL = "Could not start the checkout. Try again in a moment."
ALREADY_SUBSCRIBED_CODE = "recruiting_already_subscribed"
ALREADY_SUBSCRIBED_DETAIL = (
    "You already have a subscription. Manage it from your billing page."
)
NO_BILLING_CODE = "recruiting_no_billing"
NO_BILLING_DETAIL = "There is no subscription to manage on this account."
PORTAL_FAILED_DETAIL = "Could not open your billing page. Try again in a moment."


class RecruitingCheckoutError(RuntimeError):
    """Stripe did not create the checkout or billing portal session."""

    code = CHECKOUT_FAILED_CODE


class RecruitingAlreadySubscribedError(RuntimeError):
    """The account has a live subscription already."""

    code = ALREADY_SUBSCRIBED_CODE


class RecruitingNoBillingError(RuntimeError):
    """The account has nothing to manage in the billing portal."""

    code = NO_BILLING_CODE


def safe_return_path(value: object) -> str:
    """``value`` if it is a relative path under ``/recruiting/``, else the default.

    Only a plain path (optionally with a query) is kept: no scheme, host,
    fragment, backslash, whitespace or dot segment, so the redirect Stripe
    makes cannot leave the frontend.
    """
    if not isinstance(value, str) or len(value) > _MAX_RETURN_PATH_CHARS:
        return DEFAULT_RETURN_PATH
    if not value.startswith(_RETURN_PREFIX) or value.startswith("//"):
        return DEFAULT_RETURN_PATH
    if any(char.isspace() or char in "\\#" for char in value):
        return DEFAULT_RETURN_PATH
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        return DEFAULT_RETURN_PATH
    parts = urlsplit(value)
    if parts.scheme or parts.netloc:
        return DEFAULT_RETURN_PATH
    if any(segment in (".", "..") for segment in parts.path.split("/")):
        return DEFAULT_RETURN_PATH
    return value


def _with_pass_param(path: str, outcome: str) -> str:
    return f"{path}{'&' if '?' in path else '?'}pass={outcome}"


class RecruitingPassService:
    """Pass purchase, grants, and the account's plan.

    ``subscription_service`` creates Stripe sessions; ``tier_resolver`` maps a user
    to their tier policy; ``frontend_url`` overrides ``BASE_FRONTEND_URL``;
    ``clock`` is the present.
    """

    def __init__(
        self,
        *,
        subscription_service: SubscriptionService | None = None,
        tier_resolver: Callable = resolve_ai_tier,
        frontend_url: str | None = None,
        clock: Callable[[], datetime] = timezone.now,
    ):
        self._subscription_service = subscription_service
        self._resolve_tier = tier_resolver
        self._frontend_url = frontend_url
        self._now = clock

    @property
    def subscriptions(self) -> SubscriptionService:
        if self._subscription_service is None:
            self._subscription_service = SubscriptionService()
        return self._subscription_service

    # -- reads ----------------------------------------------------------------

    def is_extended(self, user) -> bool:
        """Whether ``user`` is on the extended budget, by any route."""
        return self._resolve_tier(user).name in EXTENDED_TIERS

    def active_until(self, user, *, now: datetime | None = None) -> datetime | None:
        """When ``user``'s unbroken pass cover from now ends; ``None`` without one.

        Passes that start before the cover so far ends extend it, so passes
        bought back to back read as one; a later pass after a gap does not.
        """
        if not getattr(user, "pk", None):
            return None
        now = now or self._now()
        cover_end = now
        covered = False
        for starts_at, expires_at, ended_at in (
            RecruitingPass.objects.filter(user=user, expires_at__gt=now)
            .order_by("starts_at", "id")
            .values_list("starts_at", "expires_at", "subscription__ended_at")
        ):
            if ended_at is not None:
                expires_at = min(expires_at, ended_at)
            if expires_at <= now:
                continue
            if starts_at > cover_end:
                break
            covered = True
            cover_end = max(cover_end, expires_at)
        return cover_end if covered else None

    def plan(self, user) -> dict:
        """The account's plan, as ``recruiting/access/`` reports it."""
        return {
            "extended": self.is_extended(user),
            "pass_expires_at": self.active_until(user),
            "pass_price_usd": PASS_PRICE_USD,
            "pass_interval": PASS_INTERVAL,
            "subscription": self.subscription(user),
        }

    def subscription(self, user) -> Subscription | None:
        """``user``'s live subscription; ``None`` without one."""
        if not getattr(user, "pk", None):
            return None
        return (
            Subscription.objects.live()
            .filter(user=user, purpose=PaymentPurpose.RECRUITING_PASS)
            .order_by("-id")
            .first()
        )

    # -- buying -----------------------------------------------------------------

    def create_checkout(self, user, return_path: object = None) -> str:
        """A Stripe Checkout URL for the subscription.

        The recruiter comes back to ``return_path`` (see ``safe_return_path``)
        with ``pass=success`` or ``pass=cancelled`` added to its query. Raises
        ``RecruitingAlreadySubscribedError`` or ``RecruitingCheckoutError``.
        """
        path = safe_return_path(return_path)
        try:
            url = self.subscriptions.create_checkout_session(
                user=user,
                purpose=PaymentPurpose.RECRUITING_PASS,
                amount=PASS_PRICE_CENTS,
                product_name=PASS_PRODUCT_NAME,
                success_url=self._frontend(_with_pass_param(path, "success")),
                cancel_url=self._frontend(_with_pass_param(path, "cancelled")),
            )
        except AlreadySubscribedError as error:
            raise RecruitingAlreadySubscribedError from error
        except Exception as error:  # noqa: BLE001  # Stripe raises many types
            logger.exception("recruiting pass checkout failed (user=%s)", user.id)
            raise RecruitingCheckoutError(str(error)) from error
        if not url:
            raise RecruitingCheckoutError("Stripe returned no checkout URL")
        return url

    def create_portal(self, user, return_path: object = None) -> str:
        """A Stripe billing portal URL coming back to ``return_path``.

        Raises ``RecruitingNoBillingError`` or ``RecruitingCheckoutError``.
        """
        try:
            url = self.subscriptions.create_portal_session(
                user=user, return_url=self._frontend(safe_return_path(return_path))
            )
        except NoStripeCustomerError as error:
            raise RecruitingNoBillingError from error
        except Exception as error:  # noqa: BLE001  # Stripe raises many types
            logger.exception("recruiting billing portal failed (user=%s)", user.id)
            raise RecruitingCheckoutError(str(error)) from error
        if not url:
            raise RecruitingCheckoutError("Stripe returned no portal URL")
        return url

    def _frontend(self, path: str) -> str:
        return (self._frontend_url or settings.BASE_FRONTEND_URL).rstrip("/") + path

    # -- granting -----------------------------------------------------------------

    def grant_for_invoice(
        self,
        payment: Payment,
        subscription: Subscription,
        period_start: datetime,
        period_end: datetime,
    ) -> RecruitingPass:
        """The pass for the period ``payment`` paid for, adding it the first time.

        Idempotent: a payment that already has a pass gets that pass back. The
        price is not checked, since Stripe charges a subscription the price it
        was sold at, which need not be today's.
        """
        recruiting_pass, created = RecruitingPass.objects.get_or_create(
            payment=payment,
            defaults={
                "user_id": subscription.user_id,
                "subscription": subscription,
                "starts_at": period_start,
                "expires_at": period_end,
                "source": RecruitingPass.Source.PURCHASE,
            },
        )
        if created:
            self._log_granted(recruiting_pass)
        return recruiting_pass

    def grant_for_one_off(self, payment: Payment) -> RecruitingPass | None:
        """The pass a one-off ``payment`` bought, extending any cover there is.

        Idempotent, as ``grant_for_invoice``. A deleted account gets none, and
        the payment is reported for a refund.
        """
        with transaction.atomic():
            users = get_user_model().objects.select_for_update()
            user = users.filter(pk=payment.user_id).first()
            existing = RecruitingPass.objects.filter(payment=payment).first()
            if existing is not None:
                return existing
            if user is None:
                logger.error(
                    "Payment %s is for a pass of a deleted account and needs a refund",
                    payment.id,
                )
                return None
            starts_at = self.active_until(user) or self._now()
            recruiting_pass = RecruitingPass.objects.create(
                user=user,
                starts_at=starts_at,
                expires_at=starts_at + timedelta(days=ONE_OFF_PASS_DAYS),
                source=RecruitingPass.Source.PURCHASE,
                payment=payment,
            )
        self._log_granted(recruiting_pass)
        return recruiting_pass

    def grant_manual(
        self, user, *, days: int = MANUAL_PASS_DAYS, granted_by=None
    ) -> RecruitingPass:
        """Grant ``user`` a pass of ``days`` by hand, extending any they have."""
        with transaction.atomic():
            recruiting_pass = self._add_manual(
                self._locked_user(user.pk), days, granted_by
            )
        self._log_granted(recruiting_pass)
        return recruiting_pass

    def invite(
        self, email: str, *, days: int = MANUAL_PASS_DAYS, created_by=None
    ) -> RecruitingPassInvite:
        """Leave a grant of ``days`` for whoever verifies ``email`` first.

        For someone without an account; grant an existing one with
        ``grant_manual``.
        """
        return RecruitingPassInvite.objects.create(
            email=email, days=days, created_by=created_by
        )

    def revoke_manual(self, user) -> int:
        """End ``user``'s hand-granted passes now; how many it changed.

        Purchased passes are left alone: those end by cancelling the
        subscription in Stripe.
        """
        now = self._now()
        with transaction.atomic():
            self._locked_user(user.pk)
            passes = RecruitingPass.objects.filter(
                user_id=user.pk,
                source=RecruitingPass.Source.MANUAL,
                expires_at__gt=now,
            )
            not_started = passes.filter(starts_at__gt=now).update(
                starts_at=now, expires_at=now
            )
            ended = passes.filter(starts_at__lte=now).update(expires_at=now)
        if ended or not_started:
            logger.info(
                "recruiting passes revoked (user=%s, count=%s)",
                user.pk,
                ended + not_started,
            )
        return ended + not_started

    def claim_invites(self, user) -> list[RecruitingPass]:
        """Turn the unclaimed invites for ``user``'s verified emails into passes.

        Each starts where the cover so far ends, so two invites add up.
        Idempotent: a claimed invite is never claimed again.
        """
        emails = {
            email.lower()
            for email in EmailAddress.objects.filter(
                user_id=user.pk, verified=True
            ).values_list("email", flat=True)
        }
        if not emails:
            return []
        granted = []
        with transaction.atomic():
            locked = self._locked_user(user.pk)
            invites = (
                RecruitingPassInvite.objects.select_for_update()
                .filter(email__in=emails, claimed_at__isnull=True)
                .order_by("id")
            )
            for invite in invites:
                recruiting_pass = self._add_manual(
                    locked, invite.days, invite.created_by_id
                )
                invite.claimed_at = self._now()
                invite.recruiting_pass = recruiting_pass
                invite.save(update_fields=["claimed_at", "recruiting_pass"])
                granted.append(recruiting_pass)
        for recruiting_pass in granted:
            self._log_granted(recruiting_pass)
        return granted

    def _add_manual(self, locked_user, days: int, granted_by) -> RecruitingPass:
        starts_at = self.active_until(locked_user) or self._now()
        return RecruitingPass.objects.create(
            user=locked_user,
            starts_at=starts_at,
            expires_at=starts_at + timedelta(days=days),
            source=RecruitingPass.Source.MANUAL,
            granted_by_id=getattr(granted_by, "pk", granted_by),
        )

    @staticmethod
    def _log_granted(recruiting_pass: RecruitingPass) -> None:
        logger.info(
            "recruiting pass %s granted (user=%s, source=%s, expires=%s)",
            recruiting_pass.id,
            recruiting_pass.user_id,
            recruiting_pass.source,
            recruiting_pass.expires_at.isoformat(),
        )

    @staticmethod
    def _locked_user(user_id):
        # Serializes grants per user, so two grants cannot both start "now".
        user_model = get_user_model()
        return user_model._default_manager.select_for_update().get(pk=user_id)
