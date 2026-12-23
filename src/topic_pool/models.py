"""Funding pools for a topic, the questions people back in them, and their rounds.

A topic pool and each of its questions keep their money in a ``FundingPool``
behind a ``Grant`` of its own kind, so contributions, fees and refunds work as
they do for RFPs. The models here hold everything a grant does not.
"""

from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import Q

from hub.models import Hub
from purchase.models import FundingPool, Grant, GrantApplication
from utils.models import DefaultModel


class TopicPool(DefaultModel):
    """A topic that is always open: people ask, back and fund questions in it."""

    slug = models.SlugField(max_length=100, unique=True)
    name = models.CharField(max_length=100)
    tagline = models.CharField(max_length=255, blank=True)
    about = models.TextField(blank=True)
    image_url = models.TextField(blank=True)
    hero_image_url = models.TextField(blank=True)
    is_public = models.BooleanField(
        default=False, db_comment="Whether people other than moderators see it."
    )
    hub = models.ForeignKey(
        Hub,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="topic_pools",
        db_comment="Open RFPs in this hub are shown beside the pool.",
    )
    lead = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="led_topic_pools",
    )
    grant = models.OneToOneField(
        Grant,
        on_delete=models.PROTECT,
        related_name="topic_pool",
        db_comment="Holds the money given to the whole topic.",
    )
    backers_needed = models.PositiveSmallIntegerField(
        default=10, db_comment="Backers a question needs before it is reviewed."
    )
    person_cap_usd = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal(100),
        db_comment="The most of one person's pledge that counts toward the match.",
    )
    question_share_cap = models.DecimalField(
        max_digits=4,
        decimal_places=3,
        default=Decimal("0.25"),
        db_comment="The largest part of a round one question can get, 0 to 1.",
    )

    def __str__(self):
        return self.name

    @property
    def pot(self) -> FundingPool:
        return self.grant.funding_pool


class PoolRound(DefaultModel):
    """One turn of a pool: its money is split when the round closes."""

    class Status(models.TextChoices):
        UPCOMING = "UPCOMING", "Upcoming"
        OPEN = "OPEN", "Open"
        PAID = "PAID", "Paid"

    topic_pool = models.ForeignKey(
        TopicPool, on_delete=models.CASCADE, related_name="rounds"
    )
    number = models.PositiveSmallIntegerField()
    opens_on = models.DateField()
    closes_on = models.DateField()
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.UPCOMING
    )
    total_usd = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        db_comment="What it paid out to questions. Null until it closes.",
    )
    rsc_usd_rate = models.FloatField(
        null=True, blank=True, db_comment="RSC price used when the round closed."
    )
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="closed_pool_rounds",
    )

    class Meta:
        ordering = ["number"]
        constraints = [
            models.UniqueConstraint(
                fields=["topic_pool", "number"], name="unique_pool_round_number"
            ),
            models.UniqueConstraint(
                fields=["topic_pool"],
                condition=Q(status="OPEN"),
                name="one_open_round_per_pool",
            ),
        ]

    def __str__(self):
        return f"{self.topic_pool} round {self.number}"


class RoundCommitment(DefaultModel):
    """Money promised to a round in dollars, paid in RSC when the round closes.

    Paying on closing day keeps the promised amount true whatever the RSC price
    does in between.
    """

    class Kind(models.TextChoices):
        PARTNER = "PARTNER", "Partner"
        RESEARCHHUB = "RESEARCHHUB", "ResearchHub"

    round = models.ForeignKey(
        PoolRound, on_delete=models.CASCADE, related_name="commitments"
    )
    kind = models.CharField(max_length=16, choices=Kind.choices)
    label = models.CharField(max_length=100)
    about = models.CharField(max_length=255, blank=True)
    image_url = models.TextField(blank=True)
    amount_usd = models.DecimalField(max_digits=12, decimal_places=2)
    giver = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="pool_commitments",
        db_comment="Account the RSC is taken from when the round closes.",
    )

    def __str__(self):
        return f"{self.label}: ${self.amount_usd}"


class PoolQuestion(DefaultModel):
    """A question people back. Its post, pledges and proposals hang off ``grant``."""

    class Status(models.TextChoices):
        GATHERING = "GATHERING", "Gathering backers"
        IN_REVIEW = "IN_REVIEW", "In review"
        NEEDS_REWORDING = "NEEDS_REWORDING", "Needs rewording"
        DECLINED = "DECLINED", "Declined"
        IN_ROUND = "IN_ROUND", "In the round"
        PAID = "PAID", "Paid"
        STUDYING = "STUDYING", "Studying"
        ANSWERED = "ANSWERED", "Answered"

    topic_pool = models.ForeignKey(
        TopicPool, on_delete=models.PROTECT, related_name="questions"
    )
    grant = models.OneToOneField(
        Grant,
        on_delete=models.PROTECT,
        related_name="pool_question",
        db_comment="Holds the money pledged to this question.",
    )
    slug = models.SlugField(max_length=100, unique=True)
    detail = models.TextField(blank=True, db_comment="Why the asker wants to know.")
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.GATHERING
    )
    asked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="pool_questions",
        db_comment="Null for a question ResearchHub put forward.",
    )
    rolled_over_from = models.PositiveSmallIntegerField(
        null=True, blank=True, db_comment="The last round that closed without it."
    )
    image_url = models.TextField(blank=True)
    check_how = models.TextField(blank=True)
    check_yes_if = models.TextField(blank=True)
    check_no_if = models.TextField(blank=True)
    signal = models.JSONField(
        null=True,
        blank=True,
        db_comment="Where the claim is going round, and today's evidence for it.",
    )

    class Meta:
        indexes = [models.Index(fields=["topic_pool", "status"])]

    def __str__(self):
        return self.slug

    @property
    def pot(self) -> FundingPool:
        return self.grant.funding_pool

    @property
    def takes_proposals(self) -> bool:
        """Scientists can propose from the day it is asked, except while its
        wording is changing, and until it is declined or answered."""
        return self.status not in (
            self.Status.NEEDS_REWORDING,
            self.Status.DECLINED,
            self.Status.ANSWERED,
        )


class QuestionReview(DefaultModel):
    """A reviewer's answer to: could a study answer this question?"""

    class Verdict(models.TextChoices):
        APPROVED = "APPROVED", "Approved"
        NEEDS_REWORDING = "NEEDS_REWORDING", "Needs rewording"
        DECLINED = "DECLINED", "Declined"

    question = models.ForeignKey(
        PoolQuestion, on_delete=models.CASCADE, related_name="reviews"
    )
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="pool_question_reviews",
    )
    verdict = models.CharField(max_length=16, choices=Verdict.choices)
    note = models.TextField()

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.question}: {self.verdict}"


class RoundMatch(DefaultModel):
    """What a question got from a round when it closed."""

    round = models.ForeignKey(
        PoolRound, on_delete=models.PROTECT, related_name="matches"
    )
    question = models.OneToOneField(
        PoolQuestion, on_delete=models.PROTECT, related_name="match"
    )
    backers = models.PositiveIntegerField()
    share = models.DecimalField(max_digits=8, decimal_places=7)
    amount_usd = models.DecimalField(max_digits=12, decimal_places=2)
    amount_rsc = models.DecimalField(max_digits=19, decimal_places=10)

    def __str__(self):
        return f"{self.question}: ${self.amount_usd}"


class QuestionProposal(DefaultModel):
    """A scientist's offer to answer a question, and once picked, its study.

    The proposal itself is a preregistration post with a fundraise, linked to the
    question by ``application``.
    """

    # The part of the price paid when a study is picked, and what it is paid for
    # later. The later parts stay in the question's pot until then.
    FIRST_PART = Decimal("0.4")
    MILESTONES = (
        ("To start", Decimal("0.4")),
        ("Halfway", Decimal("0.3")),
        ("Results in", Decimal("0.3")),
    )

    question = models.ForeignKey(
        PoolQuestion, on_delete=models.PROTECT, related_name="proposals"
    )
    application = models.OneToOneField(
        GrantApplication, on_delete=models.CASCADE, related_name="question_proposal"
    )
    plan = models.TextField()
    price_usd = models.DecimalField(max_digits=12, decimal_places=2)
    months = models.PositiveSmallIntegerField()
    picked_on = models.DateField(null=True, blank=True)
    picked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="picked_question_studies",
    )
    first_payment_usd = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal(0)
    )

    def __str__(self):
        return f"Proposal {self.id} for {self.question}"
