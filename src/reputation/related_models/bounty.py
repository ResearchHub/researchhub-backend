from datetime import UTC, datetime, timedelta

from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.db import models, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from reputation.related_models.escrow import Escrow
from reputation.services.bounty_refund_service import split_refund
from utils.models import DefaultModel


def get_default_expiration_date():
    now = datetime.now(UTC)
    date = now + timedelta(days=14)
    return date


class Bounty(DefaultModel):
    class Type(models.TextChoices):
        REVIEW = "REVIEW", _("REVIEW")
        ANSWER = "ANSWER", _("ANSWER")
        OTHER = "GENERIC_COMMENT", _("GENERIC_COMMENT")

    OPEN = "OPEN"
    ASSESSMENT = "ASSESSMENT"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"
    CLOSED = "CLOSED"
    status_choices = (
        (OPEN, OPEN),
        (ASSESSMENT, ASSESSMENT),
        (CLOSED, CLOSED),
        (CANCELLED, CANCELLED),
        (EXPIRED, EXPIRED),
    )

    expiration_date = models.DateTimeField(
        null=True,
        default=get_default_expiration_date,  # Can be null for author claim bounties
    )
    assessment_end_date = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_(
            "End date for the assessment phase when managers can review and award"
            " solutions"
        ),
    )
    item_content_type = models.ForeignKey(
        ContentType, on_delete=models.CASCADE, related_name="item_bounty"
    )
    item_object_id = models.PositiveIntegerField()
    item = GenericForeignKey(
        "item_content_type",
        "item_object_id",
    )
    bounty_type = models.TextField(choices=Type.choices, null=True, blank=True)
    amount = models.DecimalField(default=0, decimal_places=10, max_digits=19)
    created_by = models.ForeignKey(
        "user.User", on_delete=models.CASCADE, related_name="bounties"
    )
    escrow = models.ForeignKey(
        "reputation.escrow", on_delete=models.CASCADE, related_name="bounties"
    )
    parent = models.ForeignKey(
        "self", on_delete=models.CASCADE, related_name="children", null=True
    )
    status = models.CharField(choices=status_choices, default=OPEN, max_length=16)
    unified_document = models.ForeignKey(
        "researchhub_document.ResearchhubUnifiedDocument",
        on_delete=models.CASCADE,
        related_name="related_bounties",
    )
    actions = GenericRelation("user.Action")
    contribution = GenericRelation(
        "reputation.Contribution",
        object_id_field="object_id",
        content_type_field="content_type",
        related_query_name="bounty",
    )

    class Meta:
        indexes = (
            models.Index(
                fields=(
                    "item_content_type",
                    "item_object_id",
                )
            ),
            models.Index(fields=["created_by"], name="bounty_creator_idx"),
        )

    def __str__(self):
        return f"Bounty: {self.id}"

    def is_open(self):
        return self.status == Bounty.OPEN

    def set_status(self, status, should_save=True):
        self.status = status
        if should_save:
            self.save()

    def get_num_days_to_expiration(self):
        """Returns the number of days until the expiration date."""
        # Get the current date with timezone
        now = timezone.now()

        # Calculate the difference between the expiration date and now
        delta = self.expiration_date - now

        # Return the number of days before expiration
        return delta.days

    def set_cancelled_status(self, should_save=True):
        self.set_status(self.CANCELLED, should_save=should_save)

    def set_expired_status(self, should_save=True):
        self.set_status(self.EXPIRED, should_save=should_save)

    def set_closed_status(self, should_save=True):
        self.set_status(self.CLOSED, should_save=should_save)

    def set_assessment_status(self, should_save=True):
        self.set_status(self.ASSESSMENT, should_save=should_save)

    def approve(self, recipient=None, payout_amount=None, solution_id=None):
        """
        Approve a bounty payout to a recipient
        Args:
            recipient: User to receive the payout
            payout_amount: Amount to pay out
            solution_id: The awarded BountySolution, shown in the payout email
        Returns:
            bool: Whether the payout was successful
        """
        if not recipient:
            return False

        # Validate payout amount doesn't exceed remaining escrow
        if payout_amount > self.escrow.amount_holding:
            return False

        escrow_paid = self.escrow.payout(
            recipient=recipient, payout_amount=payout_amount, solution_id=solution_id
        )
        return escrow_paid

    def close(self, status):
        """
        Refund what is left in escrow to the funders and set the bounty status.

        Returns False, with nothing refunded, if any funder's refund fails.
        """
        from reputation.services.pay_on_award_service import is_unpaid
        from user.models import User

        # Nobody paid in an unpaid bounty's own amount, so its share has no owner.
        # Anything its creator added in child bounties was paid.
        funder_id = None if is_unpaid(self) else self.created_by_id
        contributions = [
            (funder_id, self.amount),
            *self.children.values_list("created_by", "amount"),
        ]
        escrow_status = None
        if status == self.EXPIRED:
            escrow_status = Escrow.EXPIRED

        with transaction.atomic():
            self.escrow = Escrow.objects.select_for_update().get(pk=self.escrow_id)
            refunds = split_refund(self.escrow.amount_holding, contributions)
            for user_id, refund_amount in refunds.items():
                if user_id is None:
                    self.escrow.amount_holding -= refund_amount
                    self.escrow.save(update_fields=["amount_holding", "updated_date"])
                    if escrow_status == Escrow.EXPIRED:
                        self.escrow.set_expired_status(should_save=True)
                    continue
                user = User.objects.get(id=user_id)
                refunded = self.escrow.refund(user, refund_amount, status=escrow_status)
                if not refunded:
                    # Undo refunds already made to other funders, so a retry
                    # does not pay them twice.
                    transaction.set_rollback(True)
                    break
            else:
                expiration_date = datetime.now()
                self.children.update(status=status, expiration_date=expiration_date)
                self.expiration_date = expiration_date
                status_func = getattr(self, f"set_{status.lower()}_status")
                # Status func will update the status and call save on the bounty
                status_func()
                return True

        self.escrow.refresh_from_db()
        return False


class BountySolution(DefaultModel):
    class Status(models.TextChoices):
        SUBMITTED = "SUBMITTED", _("SUBMITTED")
        AWARDED = "AWARDED", _("AWARDED")
        REJECTED = "REJECTED", _("REJECTED")

    bounty = models.ForeignKey(
        Bounty, on_delete=models.CASCADE, related_name="solutions"
    )
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.SUBMITTED
    )
    awarded_amount = models.DecimalField(
        default=0,
        decimal_places=10,
        max_digits=19,
        help_text="Amount awarded to this solution",
    )
    created_by = models.ForeignKey(
        "user.User", on_delete=models.CASCADE, related_name="solutions"
    )
    content_type = models.ForeignKey(
        ContentType, on_delete=models.CASCADE, related_name="bounty_solution"
    )
    object_id = models.PositiveIntegerField()
    item = GenericForeignKey(
        "content_type",
        "object_id",
    )
    contribution = GenericRelation(
        "reputation.Contribution",
        object_id_field="object_id",
        content_type_field="content_type",
        related_query_name="bounty_solution",
    )

    def award(self, amount):
        """Award this solution with the specified amount"""
        self.awarded_amount = amount
        self.status = self.Status.AWARDED
        self.save()

    def reject(self):
        """Mark this solution as rejected"""
        self.status = self.Status.REJECTED
        self.save()
