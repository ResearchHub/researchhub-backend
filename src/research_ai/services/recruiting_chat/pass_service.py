"""The ResearchHub Recruiting pass: a one-off payment for 30 days of extended use.

- **Buying** goes through the purchase app's Stripe Checkout
  (``create_checkout``). When Stripe reports the session completed, the
  purchase app records the ``Payment`` once and sends
  ``checkout_payment_recorded`` inside that transaction; ``grant_for_payment``
  (wired in ``research_ai.signals``) then adds a ``RecruitingPass``. A payment
  has at most one pass (a unique link), so a repeated event grants nothing
  more, and a grant that fails rolls the payment back for Stripe to retry.
- **Extending**: a new pass starts where the account's current cover ends
  (``active_until``), so buying while a pass runs adds 30 days to its expiry.
- **Effect**: while a pass covers the present the account resolves to the
  ``invited`` Research AI tier (``resolve_ai_tier``). Nothing runs when it
  lapses; resolution simply stops finding it.
- **Extended** (``is_extended``) is the one notion that gates the paid
  recruiting features: the resolved tier is ``invited`` or ``privileged``,
  however the account got there (a pass, a hand grant, staff).

Price and length are ``PASS_PRICE_USD`` and ``PASS_DAYS``.
"""

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from purchase.related_models.payment_model import Payment, PaymentPurpose
from purchase.services.payment_service import PaymentService
from research_ai.models import RecruitingPass
from research_ai.services.usage_budget import resolve_ai_tier
from research_ai.services.usage_budget.config import EXTENDED_TIERS

logger = logging.getLogger(__name__)

PASS_PRICE_USD = 50
PASS_DAYS = 30
PASS_PRICE_CENTS = PASS_PRICE_USD * 100
PASS_PRODUCT_NAME = f"ResearchHub Recruiting pass ({PASS_DAYS} days)"

DEFAULT_RETURN_PATH = "/recruiting/search"
_RETURN_PREFIX = "/recruiting/"
_MAX_RETURN_PATH_CHARS = 500

# Refusal and failure codes the REST API returns (``code`` in the body).
PASS_REQUIRED_CODE = "recruiting_pass_required"
PASS_REQUIRED_DETAIL = "Email lookup comes with the ResearchHub Recruiting pass."
CHECKOUT_FAILED_CODE = "recruiting_checkout_failed"
CHECKOUT_FAILED_DETAIL = "Could not start the checkout. Try again in a moment."


class RecruitingCheckoutError(RuntimeError):
    """Stripe did not create the checkout session."""

    code = CHECKOUT_FAILED_CODE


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

    ``payment_service`` creates Stripe sessions; ``tier_resolver`` maps a user
    to their tier policy; ``frontend_url`` overrides ``BASE_FRONTEND_URL``;
    ``clock`` is the present.
    """

    def __init__(
        self,
        *,
        payment_service: PaymentService | None = None,
        tier_resolver: Callable = resolve_ai_tier,
        frontend_url: str | None = None,
        clock: Callable[[], datetime] = timezone.now,
    ):
        self._payment_service = payment_service
        self._resolve_tier = tier_resolver
        self._frontend_url = frontend_url
        self._now = clock

    @property
    def payments(self) -> PaymentService:
        if self._payment_service is None:
            self._payment_service = PaymentService()
        return self._payment_service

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
        for starts_at, expires_at in (
            RecruitingPass.objects.filter(user=user, expires_at__gt=now)
            .order_by("starts_at", "id")
            .values_list("starts_at", "expires_at")
        ):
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
            "pass_days": PASS_DAYS,
        }

    # -- buying -----------------------------------------------------------------

    def create_checkout(self, user, return_path: object = None) -> str:
        """A Stripe Checkout URL for one pass; raises ``RecruitingCheckoutError``.

        The recruiter comes back to ``return_path`` (see ``safe_return_path``)
        with ``pass=success`` or ``pass=cancelled`` added to its query.
        """
        path = safe_return_path(return_path)
        base = (self._frontend_url or settings.BASE_FRONTEND_URL).rstrip("/")
        try:
            session = self.payments.create_checkout_session(
                user_id=user.id,
                purpose=PaymentPurpose.RECRUITING_PASS,
                amount=PASS_PRICE_CENTS,
                success_url=base + _with_pass_param(path, "success"),
                cancel_url=base + _with_pass_param(path, "cancelled"),
                product_name=PASS_PRODUCT_NAME,
            )
        except Exception as error:  # noqa: BLE001  # Stripe raises many types
            logger.exception("recruiting pass checkout failed (user=%s)", user.id)
            raise RecruitingCheckoutError(str(error)) from error
        url = (session or {}).get("url")
        if not url:
            raise RecruitingCheckoutError("Stripe returned no checkout URL")
        return url

    # -- granting -----------------------------------------------------------------

    def grant_for_payment(self, payment: Payment) -> RecruitingPass | None:
        """The pass ``payment`` bought, granting it the first time.

        Idempotent: a payment that already has a pass gets that pass back. A
        payment below the price or not in US dollars is logged and grants
        nothing (only this service creates pass sessions, so it means a bug).
        """
        with transaction.atomic():
            user = self._locked_user(payment.user_id)
            existing = RecruitingPass.objects.filter(payment=payment).first()
            if existing is not None:
                return existing
            if (
                payment.amount < PASS_PRICE_CENTS
                or (payment.currency or "").upper() != "USD"
            ):
                logger.error(
                    "recruiting pass payment %s is %s %s, below the price; "
                    "no pass granted",
                    payment.id,
                    payment.amount,
                    payment.currency,
                )
                return None
            return self._grant(
                user, source=RecruitingPass.Source.PURCHASE, payment=payment
            )

    def grant_manual(self, user, *, days: int = PASS_DAYS) -> RecruitingPass:
        """Grant ``user`` a pass of ``days`` by hand, extending any they have."""
        with transaction.atomic():
            locked = self._locked_user(user.pk)
            return self._grant(
                locked, source=RecruitingPass.Source.MANUAL, payment=None, days=days
            )

    def _grant(self, user, *, source, payment, days: int = PASS_DAYS):
        now = self._now()
        starts_at = self.active_until(user, now=now) or now
        recruiting_pass = RecruitingPass.objects.create(
            user=user,
            starts_at=starts_at,
            expires_at=starts_at + timedelta(days=days),
            source=source,
            payment=payment,
        )
        logger.info(
            "recruiting pass %s granted (user=%s, source=%s, expires=%s)",
            recruiting_pass.id,
            user.pk,
            source,
            recruiting_pass.expires_at.isoformat(),
        )
        return recruiting_pass

    @staticmethod
    def _locked_user(user_id):
        # Serializes grants per user, so two payments cannot both start "now".
        user_model = get_user_model()
        return user_model._default_manager.select_for_update().get(pk=user_id)
