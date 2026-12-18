"""Prospect signals: people on X who say publicly that they want research done.

A run (``ProspectRun``) reads X for the watchlist's posts and for intent
phrases, has a model sort them, and keeps the wishes and interest it finds as
leads (``ProspectLead``) for the outreach team. ``ProspectQueryCursor`` and
``ProspectSeenPost`` keep a later run from reading or judging a post twice.
"""

from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone

from utils.models import DefaultModel, SoftDeletableModel

USER_MODEL = "user.User"


class AuthorKind(models.TextChoices):
    FUNDER_OR_INVESTOR = "funder_or_investor", "Funder or investor"
    FOUNDER_OR_EXECUTIVE = "founder_or_executive", "Founder or executive"
    SCIENTIST = "scientist", "Scientist"
    CLINICIAN = "clinician", "Clinician"
    JOURNALIST_OR_CREATOR = "journalist_or_creator", "Journalist or creator"
    OTHER = "other", "Other"


class ProspectWatchlistAccount(DefaultModel, SoftDeletableModel):
    """An X account whose every post a run reads.

    A removed account stays as a row, so that no later run adds it back;
    adding it by hand restores it.
    """

    class Source(models.TextChoices):
        FOUND = "found", "Found by a run"
        MANUAL = "manual", "Added by a moderator"

    class FoundBy(models.TextChoices):
        NONE = "", "None"
        INTENT = "intent", "Intent phrase search"
        GROK = "grok", "Grok search"

    class XStatus(models.TextChoices):
        UNCHECKED = "unchecked", "Not looked up yet"
        FOUND = "found", "Found on X"
        NOT_FOUND = "not_found", "Not found on X"

    handle = models.CharField(max_length=15, db_comment="X handle, without the @.")
    name = models.CharField(max_length=255, blank=True)
    bio = models.TextField(blank=True)
    followers = models.PositiveIntegerField(default=0)
    x_status = models.CharField(
        max_length=16,
        choices=XStatus.choices,
        default=XStatus.UNCHECKED,
        db_comment="Whether X knows the handle: not_found when it is mistyped, "
        "renamed or suspended. Runs do not read not_found accounts.",
    )
    kind = models.CharField(
        max_length=32,
        blank=True,
        choices=AuthorKind.choices,
        db_comment="What the bio of the post that found them says they are.",
    )
    source = models.CharField(max_length=16, choices=Source.choices)
    found_by = models.CharField(
        max_length=16, blank=True, default="", choices=FoundBy.choices
    )
    why = models.TextField(
        blank=True, db_comment="The lead's summary, or a moderator's note."
    )
    post_url = models.CharField(max_length=255, blank=True)
    added_by = models.ForeignKey(
        USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    added_at = models.DateTimeField(
        default=timezone.now, db_comment="When it was added, or last restored."
    )

    class Meta:
        db_table = "research_ai_prospect_watchlist_account"
        constraints = [
            models.UniqueConstraint(
                Lower("handle"), name="ra_prospect_watchlist_handle_ci"
            ),
        ]

    def __str__(self):
        return f"@{self.handle}"


class ProspectRun(DefaultModel):
    """One run of the prospect signals search. At most one is running; one
    past ``prospect_signals.config.RUN_SECONDS`` has failed, whatever its
    status says."""

    class Status(models.TextChoices):
        RUNNING = "running", "Running"
        DONE = "done", "Done"
        FAILED = "failed", "Failed"

    class Trigger(models.TextChoices):
        SCHEDULE = "schedule", "Schedule"
        MANUAL = "manual", "Manual"

    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.RUNNING
    )
    trigger = models.CharField(max_length=16, choices=Trigger.choices)
    include_grok = models.BooleanField(default=False)
    started_by = models.ForeignKey(
        USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        db_comment="Who started it; null for scheduled runs.",
    )
    started_at = models.DateTimeField(
        db_comment="When it was asked for; its time is counted from here."
    )
    claimed_at = models.DateTimeField(
        null=True, blank=True, db_comment="When a worker took it."
    )
    finished_at = models.DateTimeField(null=True, blank=True)
    posts_read = models.PositiveIntegerField(default=0)
    posts_judged = models.PositiveIntegerField(default=0)
    leads_found = models.PositiveIntegerField(default=0)
    wishes_found = models.PositiveIntegerField(default=0)
    accounts_added = models.PositiveIntegerField(default=0)
    grok_cost_usd = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        db_comment="What xAI charged; null when Grok did not run.",
    )
    error = models.CharField(max_length=255, blank=True)

    class Meta:
        db_table = "research_ai_prospect_run"
        constraints = [
            models.UniqueConstraint(
                fields=["status"],
                condition=Q(status="running"),
                name="ra_prospect_run_one_running",
            ),
        ]

    def __str__(self):
        return f"Prospect run {self.id} ({self.status})"


class ProspectLead(DefaultModel):
    """An X post judged a research wish or interest, with its author as they
    were then."""

    class Source(models.TextChoices):
        WATCHLIST = "watchlist", "Watchlist"
        INTENT = "intent", "Intent phrase search"
        GROK = "grok", "Grok search"

    class Signal(models.TextChoices):
        WISH = "wish", "Wish"
        INTEREST = "interest", "Interest"

    class Confidence(models.TextChoices):
        HIGH = "high", "High"
        MEDIUM = "medium", "Medium"

    class Status(models.TextChoices):
        NEW = "new", "New"
        CONTACTED = "contacted", "Contacted"
        DISMISSED = "dismissed", "Dismissed"

    post_id = models.CharField(max_length=32, unique=True)
    url = models.CharField(max_length=255)
    text = models.TextField()
    context = models.JSONField(
        null=True,
        blank=True,
        db_comment="The post it quotes or replies to: kind, author, author_name, text.",
    )
    posted_at = models.DateTimeField(null=True, blank=True)
    likes = models.PositiveIntegerField(default=0)
    source = models.CharField(max_length=16, choices=Source.choices)
    author_username = models.CharField(max_length=32)
    author_name = models.CharField(max_length=255, blank=True)
    author_bio = models.TextField(blank=True)
    author_followers = models.PositiveIntegerField(default=0)
    author_verified = models.CharField(
        max_length=32, blank=True, db_comment="X's verified_type, or none."
    )
    author_avatar_url = models.CharField(
        max_length=255,
        blank=True,
        db_comment="X profile picture URL; blank for leads saved before it was kept.",
    )
    signal = models.CharField(max_length=16, choices=Signal.choices)
    confidence = models.CharField(max_length=16, choices=Confidence.choices)
    research_area = models.TextField(blank=True)
    summary = models.TextField(blank=True)
    evidence_quote = models.TextField(blank=True)
    author_kind = models.CharField(max_length=32, choices=AuthorKind.choices)
    score = models.FloatField()
    found_at = models.DateTimeField(default=timezone.now)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.NEW)
    status_changed_by = models.ForeignKey(
        USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    status_changed_at = models.DateTimeField(null=True, blank=True)
    run = models.ForeignKey(
        ProspectRun,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="leads",
        db_comment="The run that found it; null for imported leads.",
    )

    class Meta:
        db_table = "research_ai_prospect_lead"

    def __str__(self):
        return f"Prospect lead {self.post_id} ({self.signal})"


class ProspectQueryCursor(DefaultModel):
    """How far runs have read one X search query.

    ``newest_id`` is the newest post of the last search read to its end. A
    search the post budget cut short leaves the ``resume_*`` ids, and the next
    run goes on from there instead of starting over.
    """

    query_key = models.CharField(
        max_length=12, unique=True, db_comment="First 12 hex of the query's SHA-1."
    )
    newest_id = models.CharField(
        max_length=32,
        blank=True,
        db_comment="Newest post of the last search read to its end; blank if none.",
    )
    set_at = models.DateTimeField()
    resume_until_id = models.CharField(
        max_length=32,
        blank=True,
        db_comment="Oldest post an unfinished search read; blank when none is.",
    )
    resume_newest_id = models.CharField(
        max_length=32,
        blank=True,
        db_comment="Newest post of the unfinished search: newest_id once it ends.",
    )

    class Meta:
        db_table = "research_ai_prospect_query_cursor"

    def __str__(self):
        return f"Prospect cursor {self.query_key}"


class ProspectSeenPost(models.Model):
    """An X post a run has already judged, or need not judge."""

    post_id = models.CharField(max_length=32, unique=True)
    created_date = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "research_ai_prospect_seen_post"

    def __str__(self):
        return self.post_id
