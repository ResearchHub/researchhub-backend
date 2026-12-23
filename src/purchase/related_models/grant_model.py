from datetime import UTC, datetime

from django.contrib.contenttypes.fields import GenericRelation
from django.db import models
from django.db.models import CASCADE

from purchase.related_models.constants.currency import USD
from utils.models import DefaultModel


class GrantQuerySet(models.QuerySet):
    def rfps(self):
        """Grants people know as RFPs, without the pots behind funding pools."""
        return self.filter(kind=Grant.Kind.RFP)


class Grant(DefaultModel):
    """
    Model representing a grant provided by an organization or individual.
    Unlike fundraises (seeking funding), grants represent money being given
    to support research initiatives.
    """

    # Status choices
    PENDING = "PENDING"
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    COMPLETED = "COMPLETED"
    DECLINED = "DECLINED"

    STATUS_CHOICES = (
        (PENDING, "Pending"),
        (OPEN, "Open"),
        (CLOSED, "Closed"),
        (COMPLETED, "Completed"),
        (DECLINED, "Declined"),
    )

    # Statuses in which a grant has not cleared moderation and stays hidden from
    # everyone except its creator, moderators, and hub editors.
    PENDING_MODERATION_STATUSES = (PENDING, DECLINED)

    # Visibility rule applied to preregistrations applying to this grant.
    APPLICATION_VISIBILITY_OPTIONAL = "OPTIONAL"
    APPLICATION_VISIBILITY_PRIVATE = "PRIVATE"
    APPLICATION_VISIBILITY_PUBLIC = "PUBLIC"

    APPLICATION_VISIBILITY_CHOICES = (
        (APPLICATION_VISIBILITY_OPTIONAL, "Applicant chooses"),
        (APPLICATION_VISIBILITY_PRIVATE, "Applications must be private"),
        (APPLICATION_VISIBILITY_PUBLIC, "Applications must be public"),
    )

    FUNDING = "FUNDING"
    AWARD = "AWARD"

    FUNDING_MECHANISM_CHOICES = (
        (FUNDING, "Funding"),
        (AWARD, "Award"),
    )

    class Kind(models.TextChoices):
        RFP = "RFP", "RFP"
        TOPIC_POOL = "TOPIC_POOL", "Topic pool"
        POOL_QUESTION = "POOL_QUESTION", "Pool question"

    objects = GrantQuerySet.as_manager()

    kind = models.CharField(
        choices=Kind.choices,
        default=Kind.RFP,
        max_length=16,
        db_comment=(
            "RFP is a call for proposals. The other kinds only hold the money of "
            "a topic pool or of a question in one, and are not listed as RFPs."
        ),
    )

    # Foreign key relationships
    created_by = models.ForeignKey(
        "user.User",
        on_delete=CASCADE,
        related_name="grants",
        help_text="User who created this grant entry",
    )
    unified_document = models.ForeignKey(
        "researchhub_document.ResearchhubUnifiedDocument",
        on_delete=CASCADE,
        related_name="grants",
        help_text="Associated unified document",
    )
    contacts = models.ManyToManyField(
        "user.User",
        blank=True,
        related_name="grant_contacts",
        help_text="Contact persons for this grant",
    )

    # Grant-specific fields
    amount = models.DecimalField(
        decimal_places=2, max_digits=19, help_text="Total grant amount being provided"
    )
    currency = models.CharField(
        max_length=16, default=USD, help_text="Currency of the grant amount"
    )
    organization = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Name of the granting organization",
    )
    short_title = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Short display title for the grant",
    )
    description = models.TextField(
        help_text="Grant description, requirements, and application details"
    )
    status = models.CharField(
        choices=STATUS_CHOICES,
        default=PENDING,
        max_length=32,
        help_text="Current status of the grant",
    )
    application_visibility = models.CharField(
        choices=APPLICATION_VISIBILITY_CHOICES,
        default=APPLICATION_VISIBILITY_OPTIONAL,
        max_length=16,
        help_text=(
            "Privacy rule applied to preregistrations applying to this grant. "
            "OPTIONAL lets the applicant choose; PRIVATE/PUBLIC require the "
            "applicant's preregistration to match."
        ),
    )
    funding_mechanism = models.CharField(
        choices=FUNDING_MECHANISM_CHOICES,
        default=FUNDING,
        max_length=16,
        db_comment=(
            "How money reaches proposals. FUNDING uses a community goal; "
            "AWARD has the creator pay proposals directly, with pool RSC "
            "allocated separately."
        ),
    )
    accepts_daf = models.BooleanField(
        default=False,
        db_comment=(
            "Whether the funding pool accepts donor-advised fund (Endaoment) "
            "gifts. Ignored for AWARD grants."
        ),
    )
    flags = GenericRelation("discussion.Flag")

    # Time fields
    start_date = models.DateTimeField(
        auto_now_add=True, help_text="When the grant was first posted"
    )
    end_date = models.DateTimeField(
        blank=True, null=True, help_text="Deadline for grant applications"
    )

    class Meta:
        indexes = [
            models.Index(fields=["status"]),
            models.Index(fields=["organization"]),
            models.Index(fields=["end_date"]),
        ]

    def __str__(self):
        org_name = self.organization or "Unknown Organization"
        return f"{org_name} - {self.amount} {self.currency}"

    @property
    def is_rfp(self) -> bool:
        return self.kind == self.Kind.RFP

    def is_expired(self):
        """Check if the grant application deadline has passed"""
        if self.end_date:
            return self.end_date < datetime.now(UTC)
        return False

    def is_active(self):
        """Check if the grant is currently accepting applications"""
        return self.status == self.OPEN and not self.is_expired()

    def is_pending_moderation(self):
        """Whether the grant has not yet cleared moderation.

        Grants gate their public visibility through ``Grant.status`` rather than
        the status of their backing post (which stays APPROVED).
        """
        return self.status in self.PENDING_MODERATION_STATUSES

    def get_llm_context_text(self):
        """Grant terms as prompt-ready text for LLM grounding.

        Combines the structured terms (``short_title`` + ``organization`` +
        ``description``) with the associated ``GRANT`` post body, when present.
        """
        parts = []
        if self.short_title:
            parts.append(f"Title: {self.short_title}")
        if self.organization:
            parts.append(f"Organization: {self.organization}")
        parts.append(self.description or "")
        parts.append(self.get_body() or "")
        return "\n\n".join(p for p in parts if p).strip()

    def get_body(self):
        """The full text of the `GRANT` post: its Markdown, or its plain text
        for posts without a stored body. `None` without a post or text.

        Reading the Markdown is a storage read, so call this for one grant at a
        time rather than for every grant in a feed.
        """
        posts = self.unified_document.posts.all()
        if not posts:
            return None
        post = posts[0]
        return post.get_full_markdown() or post.renderable_text or None
