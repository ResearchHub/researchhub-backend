from decimal import Decimal
from typing import Any

from django.core.exceptions import ObjectDoesNotExist
from django.core.files.storage import default_storage
from rest_framework import serializers

from ai_peer_review.serializers import ProposalKeyInsightSerializer
from feed.hot_score_utils import calculate_adjusted_score
from feed.models import FeedEntry
from feed.serializers import (
    BountyContributionSerializer,
    SimpleAuthorSerializer,
    SimpleReviewSerializer,
    SlimAuthorSerializer,
    _grant_amount,
)
from feed.services.proposal_ranking_service import ProposalRankingService
from purchase.models import Fundraise, Grant
from purchase.related_models.constants.currency import RSC, USD
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from purchase.serializers.funding_pool_serializer import (
    serialize_funding_pool_contributors,
)
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
)
from researchhub_document.related_models.constants.journey_stage import (
    JOURNEY_STAGE_REGISTERED_REPORT,
)
from researchhub_document.related_models.researchhub_post_model import ResearchhubPost
from researchhub_document.related_models.researchhub_unified_document_model import (
    ResearchhubUnifiedDocument,
)
from user.serializers import DynamicUserSerializer


class SlimReviewSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    score = serializers.FloatField(allow_null=True)
    is_assessed = serializers.BooleanField()
    counts_in_score = serializers.BooleanField()
    author = serializers.SerializerMethodField()

    def get_author(self, review):
        user = review.created_by
        if not user:
            return None
        author = getattr(user, "author_profile", None)
        if not author:
            return None
        return SlimAuthorSerializer(author).data

    def to_representation(self, review):
        return {
            "id": review.id,
            "score": review.score,
            "is_assessed": review.is_assessed,
            "counts_in_score": review.counts_in_score,
            "author": self.get_author(review),
        }


def serialize_fund_feed_metrics(
    item, item_content_type, *, discussion_count=None, review_details=None
):
    """Metrics subset used by grant/funding feed cards.

    A feed that counted a whole page at once passes the item's
    ``discussion_count`` and ``review_details``, saving a query for each."""
    metrics = {}
    if hasattr(item, "score"):
        metrics["votes"] = getattr(item, "score", 0)

    if discussion_count is not None:
        metrics["replies"] = discussion_count
    elif hasattr(item, "get_discussion_count"):
        metrics["replies"] = item.get_discussion_count()

    if hasattr(item, "children_count"):
        metrics["replies"] = getattr(item, "children_count", 0)

    if hasattr(item, "unified_document") and item.unified_document is not None:
        metrics["review_metrics"] = (
            review_details
            if review_details is not None
            else item.unified_document.get_review_details()
        )

    base_votes = metrics.get("votes", 0)
    metrics["adjusted_score"] = calculate_adjusted_score(base_votes, {})
    return metrics


def get_journal_source_proposal(post: ResearchhubPost) -> ResearchhubPost | None:
    """Return the proposal that owns a journal feed card's review context."""
    if post.document_type == PREREGISTRATION:
        return post
    journey = getattr(post, "journey", None)
    if journey is None:
        return None
    return getattr(journey, "preregistration_post", None)


def is_public_journal_source(proposal: ResearchhubPost | None) -> bool:
    """Return whether source-proposal data is safe in a public journal response."""
    if proposal is None:
        return False

    document = proposal.unified_document
    return (
        document.is_public
        and not document.is_removed
        and document.status == ResearchhubUnifiedDocument.APPROVED
    )


def serialize_journal_feed_metrics(
    item: ResearchhubPost, item_content_type: Any
) -> dict[str, Any]:
    """Serialize journal feed metrics without peer review aggregates."""
    metrics = serialize_fund_feed_metrics(item, item_content_type)
    metrics.pop("review_metrics", None)
    return metrics


def _serialize_slim_bounty(bounty):
    """Minimal bounty payload for funding feed action badges."""
    contributions = [
        BountyContributionSerializer(child).data for child in bounty.children.all()
    ]

    created_by = None
    if bounty.created_by_id:
        created_by = {"id": bounty.created_by_id}

    return {
        "id": bounty.id,
        "status": bounty.status,
        "bounty_type": bounty.bounty_type,
        "expiration_date": bounty.expiration_date,
        "amount": float(bounty.amount),
        "contributions": contributions,
        "created_by": created_by,
    }


def _serialize_slim_bounties(post):
    if not post.unified_document:
        return []

    bounties = post.unified_document.related_bounties.all()
    parent_bounties = [b for b in bounties if b.parent_id is None]
    return [_serialize_slim_bounty(bounty) for bounty in parent_bounties]


def _serialize_slim_nonprofit(
    fundraise: Fundraise,
) -> dict[str, int | str] | None:
    """Serialize the nonprofit associated with a fundraise, when present."""
    links = fundraise.nonprofit_links.all()
    if not links:
        return None

    nonprofit = links[0].nonprofit
    return {"id": nonprofit.id, "name": nonprofit.name}


def _serialize_slim_application_fundraise(application, grant):
    post = application.preregistration_post
    if not post or not hasattr(post, "unified_document") or not post.unified_document:
        return None

    ud = post.unified_document
    if not hasattr(ud, "fundraises"):
        return None

    fundraises = ud.fundraises.all()
    if not fundraises:
        return None
    fundraise = fundraises[0]

    reviews = [
        SlimReviewSerializer(r).data
        for r in ud.reviews.all()
        if r.is_assessed and not r.is_removed
    ]
    data = {
        "id": fundraise.id,
        "title": post.title,
        "nonprofit": _serialize_slim_nonprofit(fundraise),
        "reviews": reviews,
    }
    if grant.funding_mechanism != Grant.AWARD:
        usd_goal = float(fundraise.goal_amount)
        try:
            rsc_goal = RscExchangeRate.usd_to_rsc(usd_goal)
        except AttributeError:
            rsc_goal = None
        data["goal_amount"] = {"usd": usd_goal, "rsc": rsc_goal}
    return data


def _serialize_application_key_insight(application, review_by_ud):
    proposal_review = None
    if application.preregistration_post_id:
        ud = application.preregistration_post.unified_document
        if ud is not None:
            proposal_review = review_by_ud.get(ud.id)
    if proposal_review is None:
        return None
    try:
        ki = proposal_review.key_insight
    except ObjectDoesNotExist:
        return None
    return ProposalKeyInsightSerializer(ki).data


def serialize_slim_grant_applications(grant, context):
    request = context.get("request")
    viewer = getattr(request, "user", None) if request else None
    viewer_authed = viewer is not None and getattr(viewer, "is_authenticated", False)
    is_grant_reviewer = viewer_authed and grant.created_by_id == viewer.id

    # Match DynamicGrantSerializer.get_applications: moderators and hub editors
    # may view private applications on any grant, not only ones they created.
    privileged = context.get("_grant_private_app_viewer")
    if privileged is None:
        privileged = viewer_authed and (
            getattr(viewer, "moderator", False) or viewer.is_hub_editor()
        )
        context["_grant_private_app_viewer"] = privileged

    can_view_private = privileged or is_grant_reviewer
    include_key_insights = context.get("include_key_insights", False)

    review_by_ud = {}
    if include_key_insights:
        review_by_ud = {r.unified_document_id: r for r in grant.proposal_reviews.all()}

    applications = ProposalRankingService().sort_grant_applications(
        grant.applications.all()
    )
    application_data = []
    for application in applications:
        author_profile = getattr(application.applicant, "author_profile", None)
        if not author_profile:
            continue

        if not application.has_approved_proposal():
            continue

        proposal_document = application.preregistration_post.unified_document
        if not proposal_document.is_public and not can_view_private:
            if not viewer_authed:
                continue
            if application.applicant_id != viewer.id:
                continue

        entry = {
            "applicant": SlimAuthorSerializer(author_profile).data,
            "preregistration_post_id": (
                application.preregistration_post.id
                if application.preregistration_post
                else None
            ),
            "preregistration_post_slug": (
                application.preregistration_post.slug
                if application.preregistration_post
                else None
            ),
            "fundraise": _serialize_slim_application_fundraise(application, grant),
        }
        if include_key_insights:
            entry["key_insight"] = _serialize_application_key_insight(
                application, review_by_ud
            )
        application_data.append(entry)

    return application_data


def _rsc_usd_amount(rsc_amount):
    try:
        usd_amount = RscExchangeRate.rsc_to_usd(float(rsc_amount))
    except AttributeError:
        usd_amount = None
    return {"rsc": rsc_amount, "usd": usd_amount}


# Serializer context key for a page's pool contributors (pool id -> summary).
# The grant feed's view ranks them for the whole page in one batch, so a pool
# ships its contributors without a query of its own.
POOL_CONTRIBUTORS_CONTEXT_KEY = "funding_pool_contributors"


def _serialize_slim_funding_pool(pool, context):
    data = {
        "id": pool.id,
        "status": pool.status,
        "amount_holding": _rsc_usd_amount(pool.amount_holding),
        "amount_distributed": _rsc_usd_amount(pool.amount_distributed),
        "amount_raised": _pool_amount_raised(pool),
        "accepts_daf": pool.accepts_daf,
    }
    summaries = context.get(POOL_CONTRIBUTORS_CONTEXT_KEY)
    if summaries is not None:
        data["contributors"] = serialize_funding_pool_contributors(
            summaries.get(pool.id) or {"total": 0, "top": []}, context
        )
    return data


def _pool_amount_raised(pool):
    """RSC raised plus DAF dollars, as one total in both currencies."""
    raised = _rsc_usd_amount(pool.amount_raised)
    daf_usd = pool.daf_raised_cents() / 100
    if daf_usd and raised["usd"] is not None:
        raised["usd"] += daf_usd
        raised["rsc"] = pool.amount_raised + Decimal(
            str(RscExchangeRate.usd_to_rsc(daf_usd))
        )
    return raised


def _serialize_slim_grant(grant, context):
    data = {
        "id": grant.id,
        "status": grant.status,
        "amount": _grant_amount(grant),
        "organization": grant.organization,
        "short_title": grant.short_title,
        "is_expired": grant.is_expired(),
        "is_active": grant.is_active(),
        "funding_mechanism": grant.funding_mechanism,
    }

    all_applications = serialize_slim_grant_applications(grant, context)
    data["application_count"] = len(all_applications)
    data["applications"] = all_applications

    try:
        pool = grant.funding_pool
    except ObjectDoesNotExist:
        data["funding_pool"] = None
    else:
        data["funding_pool"] = _serialize_slim_funding_pool(pool, context)

    return data


class GrantFeedPostSerializer(serializers.Serializer):
    def to_representation(self, post):
        data = {
            "id": post.id,
            "slug": post.slug,
            "title": post.title,
            "type": post.document_type,
            "image_url": post.get_image_url(),
            "unified_document_id": (post.unified_document_id or None),
            "grant": None,
        }

        if (
            post.document_type == GRANT
            and post.unified_document
            and hasattr(post.unified_document, "grants")
            and post.unified_document.grants.exists()
        ):
            grant = post.unified_document.grants.first()
            data["grant"] = _serialize_slim_grant(grant, self.context)

        return data


def _serialize_slim_fundraise(fundraise, context):
    usd_goal = float(fundraise.goal_amount)
    try:
        rsc_goal = RscExchangeRate.usd_to_rsc(usd_goal)
    except AttributeError:
        rsc_goal = None

    created_by_fields = context.get("pch_dfs_get_created_by", {})
    created_by = DynamicUserSerializer(
        fundraise.created_by, context=context, **created_by_fields
    ).data

    contributor_fields = context.get("pch_dfs_get_contributors", created_by_fields)
    aggregated = fundraise.get_contributors_summary()
    top = [
        DynamicUserSerializer(entry.user, context=context, **contributor_fields).data
        for entry in aggregated.top
    ]

    return {
        "id": fundraise.id,
        "status": fundraise.status,
        "goal_amount": {"usd": usd_goal, "rsc": rsc_goal},
        "goal_currency": fundraise.goal_currency,
        "amount_raised": {
            "usd": fundraise.get_amount_raised(currency=USD),
            "rsc": fundraise.get_amount_raised(currency=RSC),
        },
        "start_date": fundraise.start_date,
        "end_date": fundraise.end_date,
        "contributors": {"total": aggregated.total, "top": top},
        "created_by": created_by,
    }


class FundingFeedPostSerializer(serializers.Serializer):
    """Minimal post payload for funding feed list responses."""

    def to_representation(self, post):
        data = {
            "id": post.id,
            "slug": post.slug,
            "title": post.title,
            "type": post.document_type,
            "image_url": post.get_image_url(),
            "institution": getattr(post, "institution", None),
            "unified_document_id": (post.unified_document_id or None),
            "authors": [],
            "reviews": [],
            "fundraise": None,
            "bounties": _serialize_slim_bounties(post),
        }

        if authors := post.ordered_authors:
            data["authors"] = SimpleAuthorSerializer(authors, many=True).data

        if post.unified_document and hasattr(post.unified_document, "reviews"):
            reviews = post.unified_document.reviews.all()
            if reviews:
                data["reviews"] = SimpleReviewSerializer(reviews, many=True).data

        if (
            post.document_type == PREREGISTRATION
            and post.unified_document
            and hasattr(post.unified_document, "fundraises")
            and post.unified_document.fundraises.exists()
        ):
            fundraise = post.unified_document.fundraises.first()
            data["fundraise"] = _serialize_slim_fundraise(fundraise, self.context)

        applications = list(post.grant_applications.all())
        if applications:
            data["funding_mechanism"] = applications[0].grant.funding_mechanism

        return data


class JournalFeedPostSerializer(serializers.Serializer):
    """Minimal post payload for journal feed list responses."""

    def to_representation(self, post: ResearchhubPost) -> dict[str, Any]:
        """Serialize a registered report with source proposal context."""
        data = {
            "id": post.id,
            "slug": post.slug,
            "title": post.title,
            "type": post.document_type,
            "image_url": self._get_image_url(post),
            "institution": getattr(post, "institution", None),
            "unified_document_id": post.unified_document_id or None,
            "authors": self.serialize_authors(post),
            "bounties": [],
            "reviews": [],
            "fundraise": None,
            "journal_state": JOURNEY_STAGE_REGISTERED_REPORT,
            "proposal": None,
        }
        proposal = get_journal_source_proposal(post)
        if not is_public_journal_source(proposal):
            return data

        data["proposal"] = self.serialize_proposal_reference(proposal)
        data["bounties"] = _serialize_slim_bounties(proposal)
        data["fundraise"] = self.serialize_proposal_fundraise(proposal)
        data["reviews"] = self.serialize_proposal_reviews(proposal)

        return data

    def serialize_authors(self, post: ResearchhubPost) -> list[dict[str, Any]]:
        """Serialize the registered report's authors."""
        return SimpleAuthorSerializer(post.ordered_authors, many=True).data

    @staticmethod
    def _get_image_url(post: ResearchhubPost) -> str | None:
        """Return the registered report image URL."""
        if not post.image:
            return None
        return default_storage.url(post.image)

    def serialize_proposal_reference(
        self, proposal: ResearchhubPost | None
    ) -> dict[str, Any] | None:
        """Serialize the source proposal reference for a journal card."""
        if proposal is None:
            return None
        return {
            "id": proposal.id,
            "slug": proposal.slug,
            "title": proposal.title,
            "unified_document_id": proposal.unified_document_id,
        }

    def serialize_proposal_fundraise(
        self, proposal: ResearchhubPost
    ) -> dict[str, Any] | None:
        """Serialize the newest completed source fundraise for a journal card."""
        if not proposal.unified_document or not hasattr(
            proposal.unified_document, "fundraises"
        ):
            return None

        fundraises = list(proposal.unified_document.fundraises.all())
        if not fundraises:
            return None
        fundraise = fundraises[0]
        data = _serialize_slim_fundraise(fundraise, self.context)
        data["nonprofit"] = _serialize_slim_nonprofit(fundraise)
        return data

    def serialize_proposal_reviews(self, proposal: ResearchhubPost) -> list[dict]:
        """Serialize assessed reviews from the source proposal."""
        if not (
            proposal.unified_document and hasattr(proposal.unified_document, "reviews")
        ):
            return []
        reviews = proposal.unified_document.reviews.all()
        if not reviews:
            return []
        return SimpleReviewSerializer(reviews, many=True).data


class FundFeedListEntrySerializer(serializers.ModelSerializer):
    id = serializers.IntegerField()
    content_type = serializers.SerializerMethodField()
    content_object = serializers.SerializerMethodField()
    post_ids = serializers.SerializerMethodField()
    action_date = serializers.DateTimeField()
    action = serializers.CharField()
    author = serializers.SerializerMethodField()
    metrics = serializers.SerializerMethodField()

    class Meta:
        model = FeedEntry
        fields = [
            "id",
            "content_type",
            "content_object",
            "post_ids",
            "action_date",
            "action",
            "author",
            "metrics",
        ]

    post_serializer_class = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the serializer and hide optional journal routing fields."""
        super().__init__(*args, **kwargs)
        if not self.context.get("include_post_ids"):
            self.fields.pop("post_ids", None)

    def get_author(self, obj):
        if obj.user and hasattr(obj.user, "author_profile"):
            return SimpleAuthorSerializer(obj.user.author_profile).data
        return None

    def get_metrics(self, obj):
        return obj.metrics or {}

    def get_content_type(self, obj):
        return obj.content_type.model.upper()

    def get_content_object(self, obj):
        if not obj.item:
            return None
        serializer_class = self.get_post_serializer_class()
        if serializer_class is None:
            return None
        return serializer_class(obj.item, context=self.context).data

    def get_post_ids(self, obj: FeedEntry) -> dict[str, int | None]:
        """Return post ids used by frontend work-page routing."""
        proposal = get_journal_source_proposal(obj.item)
        if not is_public_journal_source(proposal):
            return {
                "grant_post_id": None,
                "proposal_post_id": None,
            }
        journey = getattr(proposal, "journey", None) if proposal is not None else None
        return {
            "grant_post_id": (
                getattr(journey, "grant_post_id", None)
                if getattr(obj.item, "has_public_grant_post", False)
                else None
            ),
            "proposal_post_id": proposal.id if proposal is not None else None,
        }

    def get_post_serializer_class(self) -> type[serializers.Serializer] | None:
        """Return the serializer used for the entry's content object."""
        return self.context.get("post_serializer_class") or self.post_serializer_class


class GrantFeedListEntrySerializer(serializers.ModelSerializer):
    id = serializers.IntegerField()
    content_type = serializers.SerializerMethodField()
    content_object = serializers.SerializerMethodField()
    action_date = serializers.DateTimeField()
    action = serializers.CharField()

    class Meta:
        model = FeedEntry
        fields = ["id", "content_type", "content_object", "action_date", "action"]

    post_serializer_class = GrantFeedPostSerializer

    def get_content_type(self, obj):
        return obj.content_type.model.upper()

    def get_content_object(self, obj):
        if not obj.item:
            return None
        serializer_class = self.post_serializer_class
        if serializer_class is None:
            return None
        return serializer_class(obj.item, context=self.context).data


class FundingFeedListEntrySerializer(FundFeedListEntrySerializer):
    post_serializer_class = FundingFeedPostSerializer

    is_nonprofit = serializers.SerializerMethodField()
    nonprofit = serializers.SerializerMethodField()
    associated_grants = serializers.SerializerMethodField()

    class Meta(FundFeedListEntrySerializer.Meta):
        fields = FundFeedListEntrySerializer.Meta.fields + [
            "is_nonprofit",
            "nonprofit",
            "associated_grants",
        ]

    def get_nonprofit(self, obj):
        if not (obj.unified_document and hasattr(obj.unified_document, "fundraises")):
            return None
        fundraises = obj.unified_document.fundraises.all()
        if not fundraises:
            return None
        links = fundraises[0].nonprofit_links.all()
        if not links:
            return None
        np = links[0].nonprofit
        return {"id": np.id, "name": np.name}

    def get_is_nonprofit(self, obj):
        return self.get_nonprofit(obj) is not None

    def get_associated_grants(self, obj):
        if not obj.item or not hasattr(obj.item, "grant_applications"):
            return []

        results = []
        for app in obj.item.grant_applications.all():
            grant = app.grant
            num_applicants = getattr(grant, "num_applicants", None)
            if num_applicants is None:
                num_applicants = grant.applications.with_approved_proposal().count()

            results.append(
                {
                    "id": grant.id,
                    "post_id": self._get_grant_post_id(grant),
                    "organization": grant.organization,
                    "short_title": grant.short_title,
                    "amount": str(grant.amount),
                    "currency": grant.currency,
                    "description": grant.description,
                    "status": grant.status,
                    "funding_mechanism": grant.funding_mechanism,
                    "image": self._get_grant_image(grant),
                    "num_applicants": num_applicants,
                }
            )
        return results

    @staticmethod
    def _get_grant_post_id(grant):
        post = grant.unified_document.posts.first()
        return post.id if post else None

    @staticmethod
    def _get_grant_image(grant):
        post = grant.unified_document.posts.first()
        return post.get_image_url() if post else None
