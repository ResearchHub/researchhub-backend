import logging
from decimal import Decimal
from typing import Any

import stripe
from django.contrib.contenttypes.models import ContentType
from django.db import IntegrityError, transaction
from django.utils import timezone

from mailing_list.services import EmailService
from paper.related_models.paper_model import Paper
from purchase.events import one_off_pass_paid
from purchase.related_models.balance_model import Balance
from purchase.related_models.constants.currency import RSC
from purchase.related_models.funding_pool_model import FundingPool
from purchase.related_models.fundraise_model import Fundraise
from purchase.related_models.payment_model import (
    Payment,
    PaymentProcessor,
    PaymentPurpose,
)
from purchase.related_models.purchase_model import Purchase
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from purchase.related_models.rsc_purchase_fee import RscPurchaseFee
from reputation.distributions import create_purchase_distribution
from reputation.distributor import Distributor
from reputation.utils import (
    calculate_bounty_fees,
    calculate_rsc_purchase_fees,
    deduct_rsc_purchase_fees,
)
from user.models import User

logger = logging.getLogger(__name__)

# Stripe fee structure (as of 2024)
STRIPE_FEE_PERCENT = Decimal("0.029")  # 2.9%
STRIPE_FEE_FIXED_CENTS = 30  # $0.30


class PaymentService:
    """Service for handling payment-related business logic."""

    def __init__(self, email_service: EmailService | None = None) -> None:
        self._emails = email_service or EmailService()

    def _get_or_create_payment(
        self, external_payment_id: str, defaults: dict
    ) -> tuple[Payment, bool]:
        """
        Atomically get or create a Payment by external_payment_id.

        Uses row-level locking to avoid duplicate credits when Stripe retries
        webhooks concurrently.
        """
        with transaction.atomic():
            payment = (
                Payment.objects.select_for_update()
                .filter(external_payment_id=external_payment_id)
                .first()
            )
            if payment:
                return payment, False

            try:
                payment = Payment.objects.create(
                    external_payment_id=external_payment_id, **defaults
                )
                return payment, True
            except IntegrityError:
                payment = Payment.objects.get(external_payment_id=external_payment_id)
                return payment, False

    def create_checkout_session(
        self,
        user_id: int,
        purpose: str,
        amount: int,
        success_url: str | None = None,
        cancel_url: str | None = None,
    ) -> dict[str, Any]:
        """
        Create a Stripe checkout session.

        Args:
            user_id: ID of the user making the payment.
            purpose: Purpose of the payment.
            amount: Amount to charge.
            success_url: URL to redirect to after successful payment.
            cancel_url: URL to redirect to after cancelled payment.

        Returns:
            Dict containing session ID and URL

        Raises:
            ValueError: If the payment purpose is not an RSC purchase.
        """
        if purpose != PaymentPurpose.RSC_PURCHASE:
            raise ValueError("Checkout sessions only support RSC purchases.")

        try:
            session = stripe.checkout.Session.create(
                payment_method_types=["card"],
                line_items=[
                    {
                        "price_data": {
                            "currency": "usd",
                            "product_data": {
                                "name": "ResearchCoin (RSC) Purchase",
                            },
                            "unit_amount": amount,
                        },
                        "quantity": 1,
                    },
                ],
                mode="payment",
                success_url=success_url,
                cancel_url=cancel_url,
                metadata={
                    "user_id": str(user_id),
                    "purpose": purpose,
                },
            )

            return {
                "id": session.get("id"),
                "url": session.get("url"),
            }
        except Exception as e:
            logger.error("Error creating checkout session: %s", e)
            raise

    @transaction.atomic
    def _process_rsc_purchase(
        self, checkout_session: stripe.checkout.Session, user_id: int
    ) -> Payment:
        """
        Process an RSC purchase payment.

        Args:
            checkout_session: Stripe checkout session object
            user_id: ID of the user making the purchase

        Returns:
            Created Payment instance
        """
        external_payment_id = (
            checkout_session["payment_intent"] or checkout_session["id"]
        )
        payment, created = self._get_or_create_payment(
            external_payment_id=external_payment_id,
            defaults={
                "amount": checkout_session["amount_total"],
                "currency": checkout_session["currency"].upper(),
                "payment_processor": PaymentProcessor.STRIPE,
                "purpose": PaymentPurpose.RSC_PURCHASE,
                "user_id": user_id,
                "object_id": user_id,
                "content_type": ContentType.objects.get(app_label="user", model="user"),
            },
        )

        if not created:
            logger.info(
                "Duplicate Stripe payment %s, skipping balance credit",
                external_payment_id,
            )
            return payment

        # Convert cents to dollars, then USD to RSC
        usd_amount = checkout_session["amount_total"] / 100
        rsc_amount = Decimal(str(RscExchangeRate.usd_to_rsc(usd_amount)))
        if not rsc_amount.is_finite() or rsc_amount <= 0:
            raise ValueError("RSC purchase amount must be positive and finite")

        # Create a purchase distribution
        purchase_distribution = create_purchase_distribution(
            user=payment.user, amount=rsc_amount
        )

        # Use distributor to create locked balance
        distributor = Distributor(
            distribution=purchase_distribution,
            recipient=payment.user,
            db_record=payment,
            timestamp=timezone.now().timestamp(),
            giver=None,  # Platform gives the RSC
            lock_type=Balance.LockType.FUNDING_CREDIT,
        )
        distributor.distribute_locked_balance()

        return payment

    def record_invoice_payment(
        self, invoice: stripe.Invoice, user_id: int, purpose: str
    ) -> tuple[Payment, bool]:
        """
        Record the payment of a subscription's invoice.

        Keyed by the invoice, so a repeated Stripe event is recorded once.

        Returns:
            Tuple of (Payment, whether it is new)
        """
        payment, created = self._get_or_create_payment(
            external_payment_id=invoice["id"],
            defaults={
                "amount": invoice["amount_paid"],
                "currency": invoice["currency"].upper(),
                "payment_processor": PaymentProcessor.STRIPE,
                "purpose": purpose,
                "user_id": user_id,
                "object_id": user_id,
                "content_type": ContentType.objects.get(app_label="user", model="user"),
            },
        )
        if not created:
            logger.info("Duplicate payment of Stripe invoice %s", invoice["id"])
        return payment, created

    @transaction.atomic
    def _record_one_off_pass(
        self, checkout_session: stripe.checkout.Session, user_id: int
    ) -> Payment:
        """
        Record a pass checkout from before passes were subscriptions, and tell it once.

        ``one_off_pass_paid`` is sent inside this transaction, so a failing receiver
        rolls the payment back for Stripe to retry.
        """
        external_payment_id = (
            checkout_session["payment_intent"] or checkout_session["id"]
        )
        payment, created = self._get_or_create_payment(
            external_payment_id=external_payment_id,
            defaults={
                "amount": checkout_session["amount_total"],
                "currency": checkout_session["currency"].upper(),
                "payment_processor": PaymentProcessor.STRIPE,
                "purpose": PaymentPurpose.RECRUITING_PASS,
                "user_id": user_id,
                "object_id": user_id,
                "content_type": ContentType.objects.get(app_label="user", model="user"),
            },
        )
        if created:
            one_off_pass_paid.send(sender=type(self), payment=payment)
        else:
            logger.info("Duplicate Stripe payment %s", external_payment_id)
        return payment

    def insert_payment_from_checkout_session(
        self, checkout_session: stripe.checkout.Session
    ) -> Payment:
        """
        Create a Payment record from a Stripe checkout session.

        Args:
            checkout_session: Stripe checkout session object

        Returns:
            Created Payment instance

        Raises:
            ValueError: If required metadata is missing
        """
        if "user_id" not in checkout_session["metadata"]:
            raise ValueError("Missing user_id in Stripe metadata")

        user_id = checkout_session["metadata"]["user_id"]
        purpose = checkout_session["metadata"].get("purpose", PaymentPurpose.APC)

        if purpose == PaymentPurpose.RSC_PURCHASE:
            return self._process_rsc_purchase(checkout_session, int(user_id))

        elif purpose == PaymentPurpose.RECRUITING_PASS:
            return self._record_one_off_pass(checkout_session, int(user_id))

        elif purpose == PaymentPurpose.APC:
            # Handle APC
            if "paper_id" not in checkout_session["metadata"]:
                raise ValueError("Missing paper_id in Stripe metadata")

            paper_id = checkout_session["metadata"]["paper_id"]

            external_payment_id = (
                checkout_session["payment_intent"] or checkout_session["id"]
            )

            payment, created = self._get_or_create_payment(
                external_payment_id=external_payment_id,
                defaults={
                    "amount": checkout_session["amount_total"],
                    "currency": checkout_session["currency"].upper(),
                    "payment_processor": PaymentProcessor.STRIPE,
                    "purpose": purpose,
                    "object_id": paper_id,
                    "content_type": ContentType.objects.get_for_model(Paper),
                    "user_id": int(user_id),
                },
            )
            if not created:
                logger.info(
                    "Duplicate Stripe payment %s, skipping APC payment creation",
                    external_payment_id,
                )
            return payment

        else:
            raise ValueError(f"Unknown payment purpose: {purpose}")

    def create_payment_intent(
        self,
        user_id: int,
        rsc_amount: Decimal,
        fundraise_id: int | None = None,
        funding_pool_id: int | None = None,
    ) -> dict[str, Any]:
        """
        Create a Stripe payment intent for RSC purchase.

        Args:
            user_id: ID of the user making the payment.
            rsc_amount: Amount of RSC to purchase (Decimal for precision).
            fundraise_id: Optional fundraise ID to auto-contribute to after purchase.
            funding_pool_id: Optional funding pool ID to auto-contribute to after
                purchase. Mutually exclusive with fundraise_id.

        Returns:
            Dict containing client_secret, payment_intent_id, and locked_rsc_amount
        """
        try:
            # Convert RSC amount to USD using current exchange rate
            # Convert Decimal to float for rsc_to_usd, then back to Decimal
            usd_amount = Decimal(str(RscExchangeRate.rsc_to_usd(float(rsc_amount))))

            # Calculate RSC purchase fees in RSC
            rsc_fees, _, _, _ = calculate_rsc_purchase_fees(Decimal(str(rsc_amount)))

            # Calculate bounty fees (platform fee) in RSC
            bounty_fee_rsc, _, _, _ = calculate_bounty_fees(Decimal(str(rsc_amount)))

            # Calculate RSC purchase fees in USD (for Stripe charge calculation)
            usd_fees, _, _, _ = calculate_rsc_purchase_fees(Decimal(str(usd_amount)))

            # Calculate bounty fees (platform fee) in USD
            # (for Stripe charge calculation)
            bounty_fee_usd, _, _, _ = calculate_bounty_fees(Decimal(str(usd_amount)))

            # Calculate Stripe fees (2.9% + $0.30)
            stripe_fee = (Decimal(str(usd_amount)) * STRIPE_FEE_PERCENT) + (
                Decimal(STRIPE_FEE_FIXED_CENTS) / 100
            )

            # Total amount = base + RSC purchase fees + bounty fees + Stripe fees
            total_fees = usd_fees + bounty_fee_usd + stripe_fee
            stripe_amount = int(
                (Decimal(str(usd_amount)) + total_fees) * 100
            )  # Convert to cents for Stripe

            metadata = {
                "user_id": str(user_id),
                "purpose": PaymentPurpose.RSC_PURCHASE,
                "locked_rsc_amount": str(rsc_amount),
                "original_currency": RSC.lower(),
                "original_amount": str(rsc_amount),
                "platform_fees_rsc": str(rsc_fees),
                "bounty_fees_rsc": str(bounty_fee_rsc),
                "stripe_fees": str(stripe_fee),
            }

            # Add fundraise_id / funding_pool_id to metadata if provided
            if fundraise_id is not None:
                metadata["fundraise_id"] = str(fundraise_id)
            if funding_pool_id is not None:
                metadata["funding_pool_id"] = str(funding_pool_id)

            # Get user's email for receipt
            user = User.objects.get(id=user_id)
            receipt_email = user.email

            payment_intent = stripe.PaymentIntent.create(
                amount=stripe_amount,
                currency="usd",
                metadata=metadata,
                automatic_payment_methods={"enabled": True},
                receipt_email=receipt_email,
            )

            return {
                "client_secret": payment_intent.client_secret,
                "payment_intent_id": payment_intent.id,
                "locked_rsc_amount": rsc_amount,
                "stripe_amount_cents": stripe_amount,
            }
        except Exception as e:
            logger.error("Error creating payment intent: %s", e)
            raise

    def process_payment_intent_confirmation(
        self, payment_intent_id: str
    ) -> tuple[Payment | None, Purchase | None]:
        """
        Process a confirmed payment intent and create a Payment record for RSC purchase.

        If a fundraise_id or funding_pool_id is present in the payment intent metadata,
        the purchased RSC will be automatically contributed in a separate transaction.
        Stripe can report the same payment more than once; it is contributed once.

        Args:
            payment_intent_id: ID of the confirmed payment intent

        Returns:
            Tuple of (Payment, Purchase or None). Purchase is returned if a
            contribution was created, otherwise None. Both are None for a payment
            intent this service did not create.
        """
        try:
            payment_intent = stripe.PaymentIntent.retrieve(payment_intent_id)

            if payment_intent.status != "succeeded":
                raise ValueError(f"Payment intent {payment_intent_id} is not succeeded")

            # Stripe also reports the PaymentIntents behind Checkout and behind
            # subscription invoices. Those carry none of our metadata, and are
            # fulfilled by their own events.
            if not payment_intent.metadata.get("user_id"):
                logger.info(
                    "Payment intent %s is not one we created, skipping",
                    payment_intent_id,
                )
                return None, None

            user_id = int(payment_intent.metadata.get("user_id"))
            purpose = payment_intent.metadata.get(
                "purpose", PaymentPurpose.RSC_PURCHASE
            )

            if purpose != PaymentPurpose.RSC_PURCHASE:
                raise ValueError(f"Unexpected payment purpose: {purpose}")

            # Get the locked RSC amount from metadata
            locked_rsc_amount = Decimal(
                payment_intent.metadata.get("locked_rsc_amount", "0")
            )

            # Process payment and credit balance in its own atomic transaction
            payment, rsc_amount = self._create_payment_and_credit_balance(
                payment_intent=payment_intent,
                user_id=user_id,
                purpose=purpose,
                locked_rsc_amount=locked_rsc_amount,
            )

            # Handle auto-contribution in a separate transaction
            # This ensures payment succeeds even if contribution fails
            contribution = None
            if payment.contribution_status == Payment.ContributionStatus.PENDING:
                payment, contribution = self._process_contribution(
                    payment_id=payment.id,
                    user_id=user_id,
                    rsc_amount=rsc_amount,
                    fundraise_id_str=payment_intent.metadata.get("fundraise_id"),
                    funding_pool_id_str=payment_intent.metadata.get("funding_pool_id"),
                )

            return payment, contribution

        except Exception as e:
            logger.error("Error processing payment intent confirmation: %s", e)
            raise

    @transaction.atomic
    def _create_payment_and_credit_balance(
        self,
        payment_intent,
        user_id: int,
        purpose: str,
        locked_rsc_amount: Decimal,
    ) -> tuple[Payment, Decimal]:
        """
        Create payment record and credit user's balance.
        This is an atomic operation - either both succeed or both fail.

        For transparency, the full amount (including fees) is credited to the
        user's locked balance, then the fees are deducted as a separate line item.

        Returns:
            Tuple of (Payment, rsc_amount credited)
        """
        payment, created = self._get_or_create_payment(
            external_payment_id=payment_intent.id,
            defaults={
                "amount": payment_intent.amount,
                "currency": payment_intent.currency.upper(),
                "payment_processor": PaymentProcessor.STRIPE,
                "purpose": purpose,
                "user_id": user_id,
                "object_id": user_id,
                "content_type": ContentType.objects.get(app_label="user", model="user"),
                "contribution_status": (
                    Payment.ContributionStatus.PENDING
                    if payment_intent.metadata.get("fundraise_id")
                    or payment_intent.metadata.get("funding_pool_id")
                    else None
                ),
            },
        )

        if not locked_rsc_amount.is_finite():
            raise ValueError("Locked RSC amount must be finite")

        # Use the locked RSC amount from metadata
        if locked_rsc_amount > 0:
            rsc_amount = locked_rsc_amount
        else:
            # Fallback: convert USD to RSC using current rate
            usd_amount = payment_intent.amount / 100
            rsc_amount = Decimal(str(RscExchangeRate.usd_to_rsc(usd_amount)))

        if not rsc_amount.is_finite() or rsc_amount <= 0:
            raise ValueError("RSC purchase amount must be positive and finite")

        if not created:
            logger.info(
                "Duplicate Stripe payment %s, skipping balance credit",
                payment_intent.id,
            )
            return payment, rsc_amount

        # Calculate RSC purchase fees (2% platform fee)
        rsc_fee, rh_fee, dao_fee, fee_obj = calculate_rsc_purchase_fees(rsc_amount)

        # Calculate platform fees (bounty fees) for future fundraise contributions
        bounty_fee, bounty_rh_fee, bounty_dao_fee, _ = calculate_bounty_fees(rsc_amount)

        if any(
            not value.is_finite() or value < 0
            for value in (
                rsc_fee,
                rh_fee,
                dao_fee,
                bounty_fee,
                bounty_rh_fee,
                bounty_dao_fee,
            )
        ):
            raise ValueError("RSC purchase fees must be non-negative and finite")

        # Credit the user's locked balance with amount + both fees for transparency
        # The fees will be deducted separately to show as line items
        gross_amount = rsc_amount + rsc_fee + bounty_fee

        purchase_distribution = create_purchase_distribution(
            user=payment.user, amount=gross_amount
        )
        distributor = Distributor(
            distribution=purchase_distribution,
            recipient=payment.user,
            db_record=payment,
            timestamp=timezone.now().timestamp(),
            giver=None,
            lock_type=Balance.LockType.FUNDING_CREDIT,
        )
        distributor.distribute_locked_balance()

        # Deduct the RSC purchase fees and distribute to revenue/dao accounts
        deduct_rsc_purchase_fees(payment.user, rsc_fee, rh_fee, dao_fee, fee_obj)

        # Create a balance record to subtract the RSC purchase fee from locked balance
        Balance.objects.create(
            user=payment.user,
            content_type=ContentType.objects.get_for_model(RscPurchaseFee),
            object_id=fee_obj.id,
            amount=f"-{rsc_fee}",
            is_locked=True,
            lock_type=Balance.LockType.FUNDING_CREDIT,
        )

        return payment, rsc_amount

    @transaction.atomic
    def _process_contribution(
        self,
        payment_id: int,
        user_id: int,
        rsc_amount: Decimal,
        fundraise_id_str: str | None,
        funding_pool_id_str: str | None,
    ) -> tuple[Payment, Purchase | None]:
        """
        Contribute a payment to its target and record the outcome with it.

        The payment row is locked, so concurrent reports of one payment cannot
        both contribute. An unexpected error leaves it PENDING for Stripe's retry.
        """
        # Import here to avoid circular imports
        from purchase.services.funding_pool_service import FundingPoolService
        from purchase.services.fundraise_service import FundraiseService

        payment = Payment.objects.select_for_update().get(id=payment_id)
        if payment.contribution_status != Payment.ContributionStatus.PENDING:
            return payment, None

        if fundraise_id_str:
            contribution = self._process_fundraise_contribution(
                fundraise_id_str=fundraise_id_str,
                user_id=user_id,
                rsc_amount=rsc_amount,
                fundraise_service=FundraiseService(),
            )
        else:
            contribution = self._process_funding_pool_contribution(
                funding_pool_id_str=funding_pool_id_str,
                user_id=user_id,
                rsc_amount=rsc_amount,
                funding_pool_service=FundingPoolService(),
            )

        payment.contribution_status = (
            Payment.ContributionStatus.COMPLETED
            if contribution
            else Payment.ContributionStatus.FAILED
        )
        payment.save(update_fields=["contribution_status", "updated_date"])

        if contribution is None:
            logger.warning("Payment %s could not be contributed", payment.id)
            transaction.on_commit(
                lambda: self._send_failed_contribution_email(payment), robust=True
            )

        return payment, contribution

    def _send_failed_contribution_email(self, payment: Payment) -> None:
        """Tell the payer their money is in their account, not where they sent it."""
        if payment.user is None:
            return
        subject = "Your contribution didn't go through"
        self._emails.send_transactional_email(
            [payment.user.email],
            subject,
            {
                "subject": subject,
                "body": (
                    "Your card was charged, but we couldn't add your contribution. "
                    "The amount you chose to give is in your account as funding "
                    "credits, which you can use to fund other research on "
                    "ResearchHub."
                ),
            },
            template="general_branded_email",
        )

    def _process_fundraise_contribution(
        self,
        fundraise_id_str: str,
        user_id: int,
        rsc_amount: Decimal,
        fundraise_service,
    ) -> Purchase | None:
        """
        Process fundraise contribution.
        Failures here do not affect the payment processing.

        Returns:
            Purchase if contribution succeeded, None otherwise
        """
        try:
            fundraise = Fundraise.objects.get(id=int(fundraise_id_str))
            user = User.objects.get(id=user_id)
        except Fundraise.DoesNotExist, User.DoesNotExist:
            return None

        contribution, error = fundraise_service.create_contribution(
            user=user,
            fundraise=fundraise,
            amount=rsc_amount,
            currency=RSC,
            check_self_contribution=False,
            use_credits=True,
        )

        return contribution if not error else None

    def _process_funding_pool_contribution(
        self,
        funding_pool_id_str: str,
        user_id: int,
        rsc_amount: Decimal,
        funding_pool_service,
    ) -> Purchase | None:
        """
        Process funding pool contribution.
        Failures here do not affect the payment processing.

        Returns:
            Purchase if contribution succeeded, None otherwise
        """
        try:
            pool = FundingPool.objects.get(id=int(funding_pool_id_str))
            user = User.objects.get(id=user_id)
        except FundingPool.DoesNotExist, User.DoesNotExist:
            return None

        try:
            return funding_pool_service.create_contribution(
                user=user,
                pool=pool,
                amount=rsc_amount,
                currency=RSC,
                use_credits=True,
            )
        except ValueError:
            return None
