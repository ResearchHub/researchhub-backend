from django.conf import settings
from django.db import models

from purchase.related_models.payment_model import PaymentPurpose
from utils.models import DefaultModel


class StripeCustomer(DefaultModel):
    """The Stripe customer an account's subscriptions are billed to."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="stripe_customer",
    )
    external_customer_id = models.CharField(max_length=255, unique=True)
    closed_at = models.DateTimeField(
        null=True,
        blank=True,
        db_comment="When a deleted account was left with nothing to pay.",
    )

    def __str__(self):
        return f"Stripe customer of user {self.user_id}"


class SubscriptionQuerySet(models.QuerySet):
    def live(self):
        """Subscriptions Stripe may still charge for."""
        return self.filter(status__in=Subscription.LIVE_STATUSES)


class Subscription(DefaultModel):
    """A Stripe subscription as Stripe last reported it.

    Stripe is the authority: ``SubscriptionService.sync`` copies its state here
    and nothing else writes it.
    """

    class Status(models.TextChoices):
        INCOMPLETE = "incomplete", "Incomplete"
        INCOMPLETE_EXPIRED = "incomplete_expired", "Incomplete expired"
        TRIALING = "trialing", "Trialing"
        ACTIVE = "active", "Active"
        PAST_DUE = "past_due", "Past due"
        CANCELED = "canceled", "Canceled"
        UNPAID = "unpaid", "Unpaid"
        PAUSED = "paused", "Paused"

    LIVE_STATUSES = (
        Status.TRIALING,
        Status.ACTIVE,
        Status.PAST_DUE,
        Status.UNPAID,
        Status.PAUSED,
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="subscriptions",
    )
    purpose = models.TextField(choices=PaymentPurpose.choices)
    external_subscription_id = models.CharField(max_length=255, unique=True)
    status = models.CharField(max_length=32, choices=Status.choices)
    cancel_at_period_end = models.BooleanField(
        default=False,
        db_comment="It will end instead of renewing.",
    )
    current_period_end = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(
        null=True, blank=True, db_comment="When it ended for good; null while live."
    )

    objects = SubscriptionQuerySet.as_manager()

    class Meta:
        indexes = [
            models.Index(
                fields=["status", "cancel_at_period_end"], name="subscription_status"
            )
        ]

    def __str__(self):
        return f"Subscription {self.external_subscription_id} ({self.status})"
