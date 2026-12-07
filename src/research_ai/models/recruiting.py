from datetime import timedelta

from django.db import models
from django.db.models import Q
from django.utils import timezone

from purchase.related_models.subscription_model import Subscription
from research_ai.models.agent import AgentConversation
from utils.models import DefaultModel, SoftDeletableModel

USER_MODEL = "user.User"


class RecruitingCandidate(DefaultModel):
    """A researcher ``find_people`` returned in one recruiting chat.

    The agent may put on the chat's list only people recorded here (or already
    on it), and the list's name, institution, metrics and papers are copied
    from ``record``, never from the model. A later search that returns the
    same person replaces the record.
    """

    conversation = models.ForeignKey(
        AgentConversation,
        on_delete=models.CASCADE,
        related_name="recruiting_candidates",
        db_index=False,
    )
    openalex_id = models.CharField(
        max_length=32, db_comment="Bare upper-case OpenAlex author id, e.g. A123."
    )
    record = models.JSONField(
        db_comment=(
            "The person as find_people built it from OpenAlex, with every matched work."
        )
    )

    class Meta:
        db_table = "research_ai_recruiting_candidate"
        constraints = [
            models.UniqueConstraint(
                fields=["conversation", "openalex_id"],
                name="ra_recruiting_candidate_unique",
            )
        ]


class RecruitingList(DefaultModel):
    """The one ranked list of researchers a recruiting chat builds.

    It also holds the search's one set of filters (see
    ``services.recruiting_chat.filters``), which the server enforces on every
    person found and listed.
    """

    conversation = models.OneToOneField(
        AgentConversation,
        on_delete=models.CASCADE,
        related_name="recruiting_list",
    )
    version = models.PositiveIntegerField(
        default=0,
        db_comment="Bumped on every change, so a client can tell it must refetch.",
    )
    filters = models.JSONField(
        default=dict,
        blank=True,
        db_comment="The search's filters, as the API shows them; empty means none.",
    )
    full_access_at = models.DateTimeField(
        null=True,
        blank=True,
        db_comment=(
            "When an extended account first viewed the list or ran a turn on "
            "it; from then on its owner sees it whole, pass or not."
        ),
    )
    filters_from_brief = models.JSONField(
        default=list,
        blank=True,
        db_comment=(
            "Filter keys whose value the agent set from the recruiter's "
            "messages and the recruiter has not changed since."
        ),
    )
    unread_change_version = models.PositiveIntegerField(
        null=True,
        blank=True,
        db_comment=(
            "Version of the latest change made outside an agent turn (the "
            "recruiter's filters); null once the agent revised the list from "
            "a read of that version or later."
        ),
    )
    filter_line_sequences = models.JSONField(
        default=list,
        db_default=[],
        blank=True,
        db_comment=(
            "Chat sequences of the lines the recruiter's filter changes wrote; "
            "every other message of theirs was typed."
        ),
    )
    # What a refill of the list works from (see ``services.recruiting_chat``'s
    # ``refill_service``); none of it is ever shown.
    brief = models.TextField(
        default="",
        db_default="",
        blank=True,
        db_comment="Who fits and who does not, as the agent last put it in set_list.",
    )
    brief_sequence = models.PositiveBigIntegerField(
        null=True,
        blank=True,
        db_comment=(
            "The chat's next message sequence when the brief was saved; messages "
            "from it on came after the brief."
        ),
    )
    people_wanted = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        db_comment="How many people the recruiter asked for; null for the default.",
    )
    searches = models.JSONField(
        default=list,
        db_default=[],
        blank=True,
        db_comment="find_people arguments of the latest agent turn that searched.",
    )
    refilled_rules = models.JSONField(
        default=list,
        db_default=[],
        blank=True,
        db_comment=(
            "The filters the list was filled under since the recruiter's message "
            "refilled_sequence."
        ),
    )
    refilled_sequence = models.PositiveBigIntegerField(
        null=True,
        blank=True,
        db_comment="The last typed message when refilled_rules was last added to.",
    )
    refill_owed_attempt = models.PositiveIntegerField(
        null=True,
        blank=True,
        db_comment=(
            "Set while the filters in force still wait for a refill: the chat's "
            "latest execution attempt when they began to."
        ),
    )

    class Meta:
        db_table = "research_ai_recruiting_list"


class RecruitingListEntry(DefaultModel, SoftDeletableModel):
    """One person on a recruiting list.

    Everything but ``rank`` and ``reason`` is copied from the person's
    ``RecruitingCandidate`` record when the agent adds them. A person the
    agent drops is deleted; one the user removes is soft-deleted instead, so
    the row keeps them off the list for good. A person a filter change takes
    off is hidden (``hidden_sequence``): the row keeps their place, reason and
    email, and they are on the list again once it is cleared.
    """

    recruiting_list = models.ForeignKey(
        RecruitingList,
        on_delete=models.CASCADE,
        related_name="entries",
        db_index=False,
    )
    openalex_id = models.CharField(max_length=32)
    rank = models.PositiveIntegerField(
        null=True,
        blank=True,
        db_comment=(
            "Place in the saved order, which shown and hidden people share and "
            "which may have gaps; null once the user removed them. The rank "
            "shown is the position among the shown people."
        ),
    )
    hidden_sequence = models.PositiveBigIntegerField(
        null=True,
        blank=True,
        db_comment=(
            "The chat's next message sequence when a filter change hid them, "
            "to tell what was typed since; null while they are shown."
        ),
    )
    reason = models.TextField(
        blank=True, db_comment="The agent's one line on why they fit."
    )
    name = models.CharField(max_length=255)
    institution = models.CharField(max_length=255, blank=True)
    country = models.CharField(max_length=8, blank=True)
    orcid = models.CharField(max_length=32, blank=True)
    h_index = models.PositiveIntegerField(null=True, blank=True)
    works_count = models.PositiveIntegerField(null=True, blank=True)
    cited_by_count = models.PositiveBigIntegerField(null=True, blank=True)
    works = models.JSONField(
        default=list,
        db_comment="Every matched work, strongest first; the first three are shown.",
    )
    # What the filters read, from the OpenAlex author record (see
    # ``filters.person_values``); empty or null when OpenAlex had no value.
    current_institutions = models.JSONField(
        default=list,
        blank=True,
        db_comment="Last known institutions: id, type, country and lineage of each.",
    )
    sector = models.CharField(
        max_length=16,
        blank=True,
        db_comment="academia, industry or other, from the first current institution.",
    )
    first_paper_year = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        db_comment="First year with a paper, ignoring strays ten or more years early.",
    )
    last_paper_year = models.PositiveSmallIntegerField(null=True, blank=True)
    # Shown only; no filter reads it, and the agent is never given it.
    past_institutions = models.JSONField(
        default=list,
        db_default=[],
        blank=True,
        db_comment=(
            "Earlier institutions, latest first: id, name, and the first and last "
            "year of the person's papers there. Empty for people listed before "
            "these were kept."
        ),
    )

    class EmailStatus(models.TextChoices):
        NONE = "none", "Not looked up"
        SEARCHING = "searching", "Searching"
        FOUND = "found", "Found"
        NOT_FOUND = "not_found", "Not found"

    email = models.CharField(
        max_length=254,
        blank=True,
        db_comment="A public address that appeared on email_source_url.",
    )
    email_source_url = models.URLField(
        max_length=2048,
        blank=True,
        db_comment="The page the address was read from.",
    )
    email_status = models.CharField(
        max_length=16, choices=EmailStatus.choices, default=EmailStatus.NONE
    )
    email_checked_at = models.DateTimeField(
        null=True,
        blank=True,
        db_comment="When the last lookup started or, once done, finished.",
    )
    linkedin_url = models.URLField(
        max_length=255,
        blank=True,
        default="",
        db_default="",
        db_comment=(
            "A linkedin.com/in profile from the last email lookup, which never "
            "reads LinkedIn itself."
        ),
    )
    linkedin_source_url = models.URLField(
        max_length=2048,
        blank=True,
        default="",
        db_default="",
        db_comment=(
            "The page that linked to linkedin_url; blank when it came from a "
            "web search result naming the person."
        ),
    )

    class Meta:
        db_table = "research_ai_recruiting_list_entry"
        constraints = [
            models.UniqueConstraint(
                fields=["recruiting_list", "openalex_id"],
                name="ra_recruiting_entry_unique",
            )
        ]

    @property
    def is_hidden(self) -> bool:
        return self.hidden_sequence is not None


class RecruitingRefillJob(DefaultModel):
    """One background refill of a recruiting list after a filter change.

    A list's latest job is its only one that may be running. A job past its
    time (``refill_state.JOB_SECONDS``) has failed, whatever its status says:
    its worker may be gone.
    """

    class Status(models.TextChoices):
        RUNNING = "running", "Running"
        DONE = "done", "Done"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    recruiting_list = models.ForeignKey(
        RecruitingList,
        on_delete=models.CASCADE,
        related_name="refill_jobs",
    )
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.RUNNING
    )
    filters = models.JSONField(
        default=dict, db_comment="The filters it refills the list under."
    )
    started_at = models.DateTimeField(
        db_comment="When it was asked for; its time is counted from here."
    )
    claimed_at = models.DateTimeField(
        null=True, blank=True, db_comment="When a worker took it."
    )
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "research_ai_recruiting_refill_job"

    def __str__(self):
        return f"Refill job {self.id} for recruiting list {self.recruiting_list_id}"


class RecruitingFeedback(DefaultModel):
    """What a recruiter told the team about Scientist Finder.

    A row with ``openalex_id`` is about one person on a search's list: there
    is one per person and search, which the recruiter may change or clear. A
    row without is a note about a search (``conversation`` set) or about the
    tool as a whole, and each one sent is kept. Nothing here reaches the
    agent or changes a list; the team reads it with ``manage.py
    recruiting_feedback``.
    """

    class Verdict(models.TextChoices):
        GOOD_FIT = "good_fit", "Good fit"
        NOT_A_FIT = "not_a_fit", "Not a fit"

    user = models.ForeignKey(
        USER_MODEL,
        on_delete=models.CASCADE,
        related_name="recruiting_feedback",
    )
    conversation = models.ForeignKey(
        AgentConversation,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="recruiting_feedback",
        db_comment="The search it is about; null when about the tool as a whole.",
    )
    openalex_id = models.CharField(
        max_length=32,
        blank=True,
        default="",
        db_comment="The listed person it is about; blank for a note.",
    )
    verdict = models.CharField(
        max_length=16,
        blank=True,
        default="",
        choices=Verdict.choices,
        db_comment="Whether the person fits; blank when not said, or for a note.",
    )
    comment = models.TextField(blank=True, default="")
    context = models.JSONField(
        default=dict,
        blank=True,
        db_comment=(
            "What the recruiter was looking at when it was saved: the person "
            "as listed (name, institution, rank, reason) or the list's size "
            "and filters."
        ),
    )

    class Meta:
        db_table = "research_ai_recruiting_feedback"
        constraints = [
            models.UniqueConstraint(
                fields=["conversation", "openalex_id"],
                condition=~Q(openalex_id=""),
                name="ra_recruiting_feedback_person",
            )
        ]

    def __str__(self):
        return f"Recruiting feedback {self.id} from user {self.user_id}"


class RecruiterProfile(DefaultModel):
    """What an account entered on the recruiting onboarding screen.

    That screen is gone and nothing creates or reads these any more: any
    account that is not blocked may use Scientist Finder. The rows are kept
    for the company and hiring focus early recruiters gave.
    """

    user = models.OneToOneField(
        USER_MODEL,
        on_delete=models.CASCADE,
        related_name="recruiter_profile",
    )
    company = models.CharField(max_length=200)
    hiring_focus = models.CharField(
        max_length=500, db_comment="What the recruiter hires for, in their words."
    )
    terms_version = models.CharField(
        max_length=32,
        db_comment="Label of the terms text accepted at onboarding, e.g. tos-2026-11.",
    )
    terms_accepted_at = models.DateTimeField()

    class Meta:
        db_table = "research_ai_recruiter_profile"


# How long a subscriber keeps access past a period while its renewal is still
# being paid: Stripe charges about an hour late, and retries a failed card.
RENEWAL_GRACE = timedelta(days=3)


class RecruitingPassQuerySet(models.QuerySet):
    def active(self, at=None):
        """Passes that give access at ``at`` (now by default).

        A pass covers its dates, unless its subscription ended earlier. One
        whose subscription is due to renew also covers ``RENEWAL_GRACE`` more.
        """
        at = at or timezone.now()
        not_ended = (
            Q(subscription__isnull=True)
            | Q(subscription__ended_at__isnull=True)
            | Q(subscription__ended_at__gt=at)
        )
        renewing = Q(
            expires_at__gt=at - RENEWAL_GRACE,
            subscription__status__in=(
                Subscription.Status.ACTIVE,
                Subscription.Status.PAST_DUE,
            ),
            subscription__cancel_at_period_end=False,
        )
        return self.filter(not_ended, starts_at__lte=at).filter(
            Q(expires_at__gt=at) | renewing
        )


class RecruitingPass(DefaultModel):
    """A stretch of time a Scientist Finder pass covers.

    While a row gives access (``active``) the account is on the ``invited``
    Research AI tier (``resolve_ai_tier``); nothing is cleaned up when it
    lapses. A subscription adds a row per paid invoice, with the dates the
    invoice paid for; staff grant one by adding a row by hand, which starts
    where the account's cover ends.
    """

    class Source(models.TextChoices):
        PURCHASE = "purchase", "Purchase"
        MANUAL = "manual", "Granted by hand"

    user = models.ForeignKey(
        USER_MODEL,
        on_delete=models.CASCADE,
        related_name="recruiting_passes",
        db_index=False,
    )
    starts_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    source = models.CharField(
        max_length=16, choices=Source.choices, default=Source.MANUAL
    )
    payment = models.OneToOneField(
        "purchase.Payment",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="recruiting_pass",
        db_comment="The Stripe payment that bought it; one pass per payment.",
    )
    subscription = models.ForeignKey(
        "purchase.Subscription",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="recruiting_passes",
        db_comment="The subscription it is a period of; null when granted by hand.",
    )
    granted_by = models.ForeignKey(
        USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        db_comment="Staff member who granted it by hand; null for purchases.",
    )

    objects = RecruitingPassQuerySet.as_manager()

    class Meta:
        db_table = "research_ai_recruiting_pass"
        indexes = [
            models.Index(
                fields=["user", "expires_at"], name="ra_recruiting_pass_user_exp"
            )
        ]

    def __str__(self):
        return f"Recruiting pass {self.id} for user {self.user_id}"


class RecruitingPassInvite(DefaultModel):
    """A hand grant waiting for the account of ``email`` to exist.

    Staff add one for someone who has not signed up. The first time an account
    has ``email`` as a verified address (email confirmed, or a social sign-up
    whose provider vouches for it) the invite becomes a ``RecruitingPass`` of
    ``days``, starting then. Deleting an unclaimed invite withdraws it.
    """

    email = models.EmailField(db_comment="Lowercased; matched to a verified address.")
    days = models.PositiveSmallIntegerField()
    created_by = models.ForeignKey(
        USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        db_comment="Staff member who left the invite; copied to the pass.",
    )
    claimed_at = models.DateTimeField(null=True, blank=True)
    recruiting_pass = models.OneToOneField(
        RecruitingPass,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="invite",
        db_comment="The pass the invite became; null until claimed.",
    )

    class Meta:
        db_table = "research_ai_recruiting_pass_invite"
        indexes = [models.Index(fields=["email"], name="ra_recruiting_invite_email")]

    def save(self, *args, **kwargs):
        self.email = self.email.strip().lower()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Recruiting pass invite {self.id} for {self.email}"
