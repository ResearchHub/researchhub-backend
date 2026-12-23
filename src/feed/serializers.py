import logging
from typing import Any

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Exists, OuterRef, Prefetch
from rest_framework import serializers

from hub.models import Hub
from paper.models import Paper
from purchase.related_models.constants.currency import RSC, USD
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from purchase.serializers import DynamicPurchaseSerializer
from purchase.serializers.funding_pool_serializer import DynamicFundingPoolSerializer
from purchase.serializers.fundraise_serializer import DynamicFundraiseSerializer
from purchase.serializers.grant_serializer import DynamicGrantSerializer
from researchhub_comment.constants.rh_comment_thread_types import REVIEW_COMMENT_TYPES
from researchhub_comment.related_models.rh_comment_model import RhCommentModel
from researchhub_document.related_models.constants import document_type
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PAPER,
    PREREGISTRATION,
)
from researchhub_document.related_models.researchhub_post_model import ResearchhubPost
from researchhub_document.related_models.researchhub_unified_document_model import (
    ResearchhubUnifiedDocument,
)
from review.models.review_model import Review
from review.serializers.review_serializer import ReviewSerializer
from user.constants.risk_score_constants import DEFAULT_SCORE
from user.models import Author, User
from user.services.funding_activity_service import FundingActivityService

from .hot_score_utils import calculate_adjusted_score
from .models import FeaturedItem, FeedEntry

logger = logging.getLogger(__name__)


class SimpleUserSerializer(serializers.ModelSerializer):
    """Minimal user serializer with just essential fields"""

    first_name = serializers.CharField(source="public_first_name", read_only=True)
    last_name = serializers.CharField(source="public_last_name", read_only=True)
    is_verified = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            "id",
            "first_name",
            "last_name",
            "is_verified",
        ]

    def get_is_verified(self, obj):
        return obj.is_verified


class SimpleAuthorSerializer(serializers.ModelSerializer):
    """Minimal author serializer with just essential fields"""

    profile_image = serializers.SerializerMethodField()
    user = SimpleUserSerializer()

    def get_profile_image(self, obj):
        try:
            if (
                hasattr(obj, "profile_image")
                and obj.profile_image.name
                and obj.profile_image.url
            ):
                return obj.profile_image.url
        except Exception:
            pass

        return None

    class Meta:
        model = Author
        fields = [
            "id",
            "first_name",
            "last_name",
            "profile_image",
            "headline",
            "user",
        ]


def _grant_amount(grant):
    usd_amount = float(grant.amount)
    try:
        rsc_amount = RscExchangeRate.usd_to_rsc(usd_amount)
    except Exception:
        rsc_amount = None
    return {"usd": usd_amount, "rsc": rsc_amount}


class SlimAuthorSerializer(serializers.ModelSerializer):
    """Minimal author payload without nested user."""

    profile_image = serializers.SerializerMethodField()

    def get_profile_image(self, obj):
        try:
            if (
                hasattr(obj, "profile_image")
                and obj.profile_image.name
                and obj.profile_image.url
            ):
                return obj.profile_image.url
        except Exception:
            pass
        return None

    class Meta:
        model = Author
        fields = ["id", "first_name", "last_name", "profile_image", "headline"]


class SimpleHubSerializer(serializers.ModelSerializer):
    """Minimal hub serializer with just essential fields"""

    class Meta:
        model = Hub
        fields = ["id", "name", "slug"]


class SimpleReviewSerializer(serializers.ModelSerializer):
    """Minimal review serializer with just essential fields"""

    author = SimpleAuthorSerializer(source="created_by.author_profile")

    class Meta:
        model = ReviewSerializer.Meta.model
        fields = [
            "author",
            "counts_in_score",
            "id",
            "is_assessed",
            "score",
        ]


class ContentObjectSerializer(serializers.Serializer):
    """Base serializer for content objects (papers, posts, etc.)"""

    id = serializers.IntegerField()
    created_date = serializers.DateTimeField()
    hub = serializers.SerializerMethodField()
    category = serializers.SerializerMethodField()
    subcategory = serializers.SerializerMethodField()
    reviews = serializers.SerializerMethodField()
    slug = serializers.CharField()
    unified_document_id = serializers.SerializerMethodField()

    def get_hub(self, obj):
        if hasattr(obj, "unified_document") and obj.unified_document:
            hub = obj.unified_document.get_primary_hub(fallback=True)
            if hub:
                return SimpleHubSerializer(hub).data
        return None

    def get_category(self, obj):
        """Return category hub if it exists"""
        if hasattr(obj, "unified_document") and obj.unified_document:
            category = obj.unified_document.hubs.filter(
                namespace=Hub.Namespace.CATEGORY
            ).first()
            if category:
                return SimpleHubSerializer(category).data
        return None

    def get_subcategory(self, obj):
        """Return subcategory hub if it exists"""
        if hasattr(obj, "unified_document") and obj.unified_document:
            subcategory = obj.unified_document.hubs.filter(
                namespace=Hub.Namespace.SUBCATEGORY
            ).first()
            if subcategory:
                return SimpleHubSerializer(subcategory).data
        return None

    def get_unified_document_id(self, obj):
        """Return unified document ID if it exists"""
        if hasattr(obj, "unified_document") and obj.unified_document:
            return obj.unified_document.id
        return None

    def get_bounty_data(self, obj):
        """Return bounty data from the unified document if it exists"""
        if hasattr(obj, "unified_document") and obj.unified_document:
            bounties = obj.unified_document.related_bounties.filter(parent__isnull=True)

            if not bounties.exists():
                return []

            return BountySerializer(bounties, many=True).data
        return []

    def get_purchase_data(self, obj):
        """Return purchase data from the unified document if it exists"""
        # Get purchases directly associated with the object
        if not hasattr(obj, "purchases"):
            return []

        context = getattr(self, "context", {})
        context["pch_dps_get_user"] = {
            "_include_fields": [
                "id",
                "first_name",
                "last_name",
                "created_date",
                "updated_date",
                "profile_image",
                "is_verified",
            ]
        }
        serializer = DynamicPurchaseSerializer(
            obj.purchases.all(),
            many=True,
            context=context,
            _include_fields=["id", "amount", "user"],
        )
        return serializer.data

    def get_reviews(self, obj):
        """Return reviews from the unified document if it exists"""
        if hasattr(obj, "unified_document") and obj.unified_document:
            # One query per document, with what the reviewer's author and
            # `is_verified` read, rather than three more per review.
            reviews = list(
                obj.unified_document.reviews.select_related(
                    "created_by__author_profile", "created_by__userverification"
                )
            )
            return SimpleReviewSerializer(reviews, many=True).data
        return []

    class Meta:
        fields = [
            "id",
            "created_date",
            "hub",
            "category",
            "subcategory",
            "reviews",
            "slug",
            "user",
            "unified_document_id",
        ]
        abstract = True


class PaperSerializer(ContentObjectSerializer):
    journal = serializers.SerializerMethodField()
    authors = SimpleAuthorSerializer(many=True)
    raw_authors = serializers.ListField()
    title = serializers.CharField()
    abstract = serializers.CharField()
    doi = serializers.CharField()
    work_type = serializers.CharField()
    bounties = serializers.SerializerMethodField()
    purchases = serializers.SerializerMethodField()
    primary_image = serializers.SerializerMethodField()
    primary_image_thumbnail = serializers.SerializerMethodField()

    def get_bounties(self, obj):
        return self.get_bounty_data(obj)

    def get_purchases(self, obj):
        return self.get_purchase_data(obj)

    def get_journal(self, obj):
        if not hasattr(obj, "unified_document") or not obj.unified_document:
            return None

        journal_hub = obj.unified_document.get_journal()
        if not journal_hub:
            return None

        return {
            "id": journal_hub.id,
            "name": journal_hub.name,
            "slug": journal_hub.slug,
            "image": journal_hub.hub_image.url if journal_hub.hub_image else None,
        }

    def get_primary_image(self, obj):
        try:
            primary_figure = obj.figures.filter(is_primary=True).first()
            if not primary_figure or not primary_figure.file:
                return None
            return primary_figure.file.url
        except Exception:
            return None

    def get_primary_image_thumbnail(self, obj):
        try:
            primary_figure = obj.figures.filter(is_primary=True).first()
            if not primary_figure or not primary_figure.thumbnail:
                return None
            return primary_figure.thumbnail.url
        except Exception:
            return None

    class Meta(ContentObjectSerializer.Meta):
        model = Paper
        fields = ContentObjectSerializer.Meta.fields + [
            "abstract",
            "title",
            "doi",
            "journal",
            "authors",
            "bounties",
            "purchases",
            "primary_image",
            "primary_image_thumbnail",
        ]


class PostSerializer(ContentObjectSerializer):
    """Serializer for researchhub posts"""

    renderable_text = serializers.SerializerMethodField()
    title = serializers.CharField()
    type = serializers.CharField(source="document_type")
    fundraise = serializers.SerializerMethodField()
    grant = serializers.SerializerMethodField()
    image_url = serializers.SerializerMethodField()
    bounties = serializers.SerializerMethodField()
    purchases = serializers.SerializerMethodField()

    def get_bounties(self, obj):
        return self.get_bounty_data(obj)

    def get_purchases(self, obj):
        return self.get_purchase_data(obj)

    def get_image_url(self, obj):
        return obj.get_image_url()

    def get_renderable_text(self, obj):
        text = obj.renderable_text[:255]
        if len(obj.renderable_text) > 255:
            text += "..."
        return text

    def get_fundraise(self, obj):
        """Return fundraise data if this is a preregistration post with fundraising"""
        if (
            hasattr(obj, "document_type")
            and obj.document_type == PREREGISTRATION
            and hasattr(obj, "unified_document")
            and obj.unified_document
            and hasattr(obj.unified_document, "fundraises")
            and obj.unified_document.fundraises.exists()
        ):
            fundraise = obj.unified_document.fundraises.first()
            context = getattr(self, "context", {})
            # Prevent circular reference by limiting user serializer fields
            context["pch_dfs_get_created_by"] = {
                "_include_fields": [
                    "id",
                    "first_name",
                    "last_name",
                    "profile_image",
                    "author_profile",
                ]
            }
            context["pch_dfs_get_contributors"] = {
                "_include_fields": [
                    "id",
                    "first_name",
                    "last_name",
                    "profile_image",
                    "author_profile",
                ]
            }
            serializer = DynamicFundraiseSerializer(
                fundraise,
                context=context,
                _include_fields=[
                    "id",
                    "status",
                    "goal_amount",
                    "goal_currency",
                    "start_date",
                    "end_date",
                    "amount_raised",
                    "contributors",
                    "created_by",
                ],
            )
            return serializer.data
        return None

    def get_grant(self, obj):
        """Return grant data if this is a grant post"""
        if (
            hasattr(obj, "document_type")
            and obj.document_type == GRANT
            and hasattr(obj, "unified_document")
            and obj.unified_document
            and hasattr(obj.unified_document, "grants")
            and obj.unified_document.grants.exists()
        ):
            grant = obj.unified_document.grants.first()
            context = getattr(self, "context", {})
            # Prevent circular reference by limiting user serializer fields
            context["pch_dgs_get_created_by"] = {
                "_include_fields": [
                    "id",
                    "first_name",
                    "last_name",
                    "profile_image",
                    "author_profile",
                ]
            }
            context["pch_dgs_get_contacts"] = {
                "_include_fields": [
                    "id",
                    "first_name",
                    "last_name",
                    "profile_image",
                    "author_profile",
                ]
            }
            serializer = DynamicGrantSerializer(
                grant,
                context=context,
                _include_fields=[
                    "id",
                    "status",
                    "amount",
                    "currency",
                    "organization",
                    "short_title",
                    "description",
                    "start_date",
                    "end_date",
                    "is_expired",
                    "is_active",
                    "created_by",
                    "contacts",
                    "applications",
                    "funding_pool",
                    "funding_mechanism",
                    "accepts_daf",
                ],
            )
            return serializer.data
        return None

    class Meta(ContentObjectSerializer.Meta):
        model = ResearchhubPost
        fields = ContentObjectSerializer.Meta.fields + [
            "title",
            "renderable_text",
            "fundraise",
            "grant",
            "type",
            "image_url",
            "bounties",
            "purchases",
        ]


class BountyContributionSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    amount = serializers.FloatField()
    author = SimpleAuthorSerializer(source="created_by.author_profile")


class BountySerializer(serializers.Serializer):
    amount = serializers.SerializerMethodField()
    bounty_type = serializers.CharField()
    contributors = serializers.SerializerMethodField()
    document_type = serializers.SerializerMethodField()
    expiration_date = serializers.DateTimeField()
    hub = serializers.SerializerMethodField()
    category = serializers.SerializerMethodField()
    subcategory = serializers.SerializerMethodField()
    id = serializers.IntegerField()
    status = serializers.CharField()
    contributions = serializers.SerializerMethodField()

    def get_amount(self, obj):
        """Return the amount from the bounty's comment"""
        if hasattr(obj, "item") and hasattr(obj.item, "bounties"):
            bounties = obj.item.bounties.all()
            return sum(bounty.amount for bounty in bounties)
        return 0

    def get_contributions(self, obj):
        """Return contributions from the bounty's comment"""
        if hasattr(obj, "item") and hasattr(obj.item, "bounties"):
            bounties = obj.item.bounties.all()
            if bounties:
                return [
                    BountyContributionSerializer(bounty).data for bounty in bounties
                ]
        return []

    def get_contributors(self, obj):
        """Return all contributors from child bounties"""
        contributors = set()

        # Get all child bounties
        if hasattr(obj, "children"):
            for child_bounty in obj.children.all():
                # Get contributor from child bounty
                user = child_bounty.created_by
                if user and hasattr(user, "author_profile") and user.author_profile:
                    contributors.add(user.author_profile)

        # Serialize contributors using SimpleAuthorSerializer
        if contributors:
            return SimpleAuthorSerializer(list(contributors), many=True).data
        return []

    def get_document_type(self, obj):
        return obj.unified_document.document_type

    def get_hub(self, obj):
        if obj.unified_document and obj.unified_document.hubs:
            hub = obj.unified_document.get_primary_hub(fallback=True)
            return SimpleHubSerializer(hub).data if hub else None
        return None

    def get_category(self, obj):
        """Return category hub if it exists"""
        hub = _get_first_namespace_hub(obj, Hub.Namespace.CATEGORY)
        return SimpleHubSerializer(hub).data if hub else None

    def get_subcategory(self, obj):
        """Return subcategory hub if it exists"""
        hub = _get_first_namespace_hub(obj, Hub.Namespace.SUBCATEGORY)
        return SimpleHubSerializer(hub).data if hub else None

    class Meta:
        fields = [
            "amount",
            "bounty_type",
            "contributors",
            "document_type",
            "expiration_date",
            "hub",
            "category",
            "subcategory",
            "id",
            "status",
            "contributions",
        ]


class FundraiseContributionContentSerializer(serializers.Serializer):
    """
    Serializer for contribution feed items (fundraise Purchase,
    funding-pool Purchase, or UsdFundraiseContribution).
    """

    id = serializers.IntegerField()
    amount = serializers.SerializerMethodField()
    currency = serializers.SerializerMethodField()
    post_id = serializers.SerializerMethodField()
    proposal_title = serializers.SerializerMethodField()
    proposal_slug = serializers.SerializerMethodField()
    unified_document_id = serializers.SerializerMethodField()
    hub = serializers.SerializerMethodField()
    category = serializers.SerializerMethodField()
    subcategory = serializers.SerializerMethodField()

    def _get_unified_document(self, obj):
        """
        Get unified document from the contribution target (fundraise or
        funding pool / grant).
        """
        from purchase.models import FundingPool, Fundraise
        from purchase.related_models.purchase_model import Purchase

        if hasattr(obj, "purchase_type"):
            if obj.purchase_type == Purchase.FUNDING_POOL_CONTRIBUTION:
                try:
                    pool = FundingPool.objects.select_related(
                        "grant__unified_document"
                    ).get(id=obj.object_id)
                    return getattr(pool.grant, "unified_document", None)
                except FundingPool.DoesNotExist:
                    return None
            try:
                fundraise = Fundraise.objects.select_related("unified_document").get(
                    id=obj.object_id
                )
                return fundraise.unified_document
            except Fundraise.DoesNotExist:
                return None
        elif hasattr(obj, "amount_cents"):
            if obj.funding_pool_id is not None:
                return getattr(obj.funding_pool.grant, "unified_document", None)
            return getattr(obj.fundraise, "unified_document", None)
        return None

    def get_amount(self, obj):
        if hasattr(obj, "amount_cents"):
            # UsdFundraiseContribution
            return obj.amount_cents / 100.0
        # Purchase (RSC)
        return float(obj.amount)

    def get_currency(self, obj):
        if hasattr(obj, "amount_cents"):
            return "USD"
        return "RSC"

    def get_post_id(self, obj):
        ud = self._get_unified_document(obj)
        if ud and hasattr(ud, "posts"):
            post = ud.posts.first()
            if post:
                return post.id
        return None

    def get_proposal_title(self, obj):
        ud = self._get_unified_document(obj)
        if ud and hasattr(ud, "posts"):
            post = ud.posts.first()
            if post:
                return post.title
        return None

    def get_proposal_slug(self, obj):
        ud = self._get_unified_document(obj)
        if ud and hasattr(ud, "posts"):
            post = ud.posts.first()
            if post:
                return post.slug
        return None

    def get_unified_document_id(self, obj):
        ud = self._get_unified_document(obj)
        return ud.id if ud else None

    def get_hub(self, obj):
        ud = self._get_unified_document(obj)
        if ud:
            hub = ud.get_primary_hub(fallback=True)
            if hub:
                return SimpleHubSerializer(hub).data
        return None

    def get_category(self, obj):
        ud = self._get_unified_document(obj)
        if ud:
            category = ud.hubs.filter(namespace=Hub.Namespace.CATEGORY).first()
            if category:
                return SimpleHubSerializer(category).data
        return None

    def get_subcategory(self, obj):
        ud = self._get_unified_document(obj)
        if ud:
            subcategory = ud.hubs.filter(namespace=Hub.Namespace.SUBCATEGORY).first()
            if subcategory:
                return SimpleHubSerializer(subcategory).data
        return None


class FundraiseCompletedContentSerializer(serializers.Serializer):
    """Serializer for a fully funded fundraise feed item (goal met)."""

    id = serializers.IntegerField()
    status = serializers.CharField()
    amount_raised = serializers.SerializerMethodField()
    goal_amount = serializers.SerializerMethodField()
    post_id = serializers.SerializerMethodField()
    proposal_title = serializers.SerializerMethodField()
    proposal_slug = serializers.SerializerMethodField()
    unified_document_id = serializers.SerializerMethodField()

    def _get_post(self, obj):
        ud = obj.unified_document
        if ud and hasattr(ud, "posts"):
            return ud.posts.first()
        return None

    def get_amount_raised(self, obj):
        try:
            usd_amount = obj.get_amount_raised(currency=USD)
        except AttributeError:
            usd_amount = None
        try:
            rsc_amount = obj.get_amount_raised(currency=RSC)
        except AttributeError:
            rsc_amount = None
        return {
            "usd": usd_amount,
            "rsc": rsc_amount,
        }

    def get_goal_amount(self, obj):
        usd_goal = float(obj.goal_amount)
        try:
            rsc_goal = RscExchangeRate.usd_to_rsc(usd_goal)
        except AttributeError:
            rsc_goal = None
        return {"usd": usd_goal, "rsc": rsc_goal}

    def get_post_id(self, obj):
        post = self._get_post(obj)
        return post.id if post else None

    def get_proposal_title(self, obj):
        post = self._get_post(obj)
        return post.title if post else None

    def get_proposal_slug(self, obj):
        post = self._get_post(obj)
        return post.slug if post else None

    def get_unified_document_id(self, obj):
        return obj.unified_document_id


class FundingActivityRecipientSerializer(serializers.Serializer):
    recipient_user = serializers.SerializerMethodField()
    amount = serializers.DecimalField(max_digits=19, decimal_places=8)
    amount_usd_cents = serializers.IntegerField()

    def get_recipient_user(self, obj):
        user = obj.recipient_user
        if user and hasattr(user, "author_profile") and user.author_profile:
            return SimpleAuthorSerializer(user.author_profile).data
        return None


class FundingActivityPeerReviewSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    comment_content_json = serializers.JSONField()
    comment_content_type = serializers.CharField()
    comment_type = serializers.CharField()
    created_date = serializers.DateTimeField()
    author = serializers.SerializerMethodField()

    def get_author(self, obj):
        author_profile = getattr(obj.created_by, "author_profile", None)
        if author_profile is None:
            return None
        return SimpleAuthorSerializer(author_profile).data


class FundingActivityContentSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    source_type = serializers.CharField()
    total_amount = serializers.DecimalField(max_digits=19, decimal_places=8)
    total_usd_cents = serializers.IntegerField()
    activity_date = serializers.DateTimeField()
    funder = serializers.SerializerMethodField()
    recipients = serializers.SerializerMethodField()
    peer_review = serializers.SerializerMethodField()

    def get_funder(self, obj):
        if (
            obj.funder
            and hasattr(obj.funder, "author_profile")
            and obj.funder.author_profile
        ):
            return SimpleAuthorSerializer(obj.funder.author_profile).data
        return None

    def get_recipients(self, obj):
        recipients = obj.recipients.select_related(
            "recipient_user__author_profile"
        ).all()
        return FundingActivityRecipientSerializer(recipients, many=True).data

    def get_peer_review(self, obj):
        comment = FundingActivityService.get_peer_review_comment(obj)
        if comment is None:
            return None
        return FundingActivityPeerReviewSerializer(comment).data


class CommentSerializer(serializers.Serializer):
    author = serializers.SerializerMethodField()
    comment_content_json = serializers.JSONField()
    comment_content_type = serializers.CharField()
    comment_type = serializers.CharField()
    document_type = serializers.SerializerMethodField()
    hub = serializers.SerializerMethodField()
    category = serializers.SerializerMethodField()
    subcategory = serializers.SerializerMethodField()
    id = serializers.IntegerField()
    paper = serializers.SerializerMethodField()
    parent_comment = serializers.SerializerMethodField()
    parent_id = serializers.IntegerField()
    post = serializers.SerializerMethodField()
    review = serializers.SerializerMethodField()
    thread_id = serializers.IntegerField()
    bounties = serializers.SerializerMethodField()
    purchases = serializers.SerializerMethodField()

    def get_author(self, obj):
        return SimpleAuthorSerializer(obj.created_by.author_profile).data

    def get_bounties(self, obj):
        return BountySerializer(obj.bounties, many=True).data

    def get_document_type(self, obj):
        if obj.unified_document:
            return obj.unified_document.document_type
        return None

    def get_hub(self, obj):
        return SimpleHubSerializer(
            obj.unified_document.get_primary_hub(fallback=True)
        ).data

    def get_category(self, obj):
        hub = _get_first_namespace_hub(obj, Hub.Namespace.CATEGORY)
        return SimpleHubSerializer(hub).data if hub else None

    def get_subcategory(self, obj):
        hub = _get_first_namespace_hub(obj, Hub.Namespace.SUBCATEGORY)
        return SimpleHubSerializer(hub).data if hub else None

    def get_paper(self, obj):
        if (
            obj.unified_document
            and obj.unified_document.document_type == document_type.PAPER
        ):
            paper = obj.unified_document.paper
            paper_data = PaperSerializer(paper).data
            paper_data["unified_document_id"] = obj.unified_document.id
            return paper_data
        return None

    def get_parent_comment(self, obj):
        if obj.parent:
            return CommentSerializer(obj.parent).data
        return None

    def get_post(self, obj):
        if obj.unified_document and hasattr(obj.unified_document, "posts"):
            post = obj.unified_document.posts.first()
            post_data = PostSerializer(post).data
            post_data["unified_document_id"] = obj.unified_document.id
            return post_data
        return None

    def get_review(self, obj):
        if hasattr(obj, "reviews") and obj.reviews.exists():
            review = obj.reviews.first()
            return ReviewSerializer(review).data
        return None

    def get_purchases(self, obj):
        if hasattr(obj, "purchases") and obj.purchases.exists():
            context = getattr(self, "context", {})
            context["pch_dps_get_user"] = {
                "_include_fields": [
                    "id",
                    "first_name",
                    "last_name",
                    "created_date",
                    "updated_date",
                    "profile_image",
                    "is_verified",
                ]
            }
            serializer = DynamicPurchaseSerializer(
                obj.purchases.all(),
                many=True,
                context=context,
                _include_fields=["id", "amount", "user", "purchase_type"],
            )
            return serializer.data
        return []

    class Meta:
        fields = [
            "comment_content_type",
            "comment_content_json",
            "comment_type",
            "document_type",
            "hub",
            "category",
            "subcategory",
            "id",
            "paper",
            "parent_id",
            "post",
            "thread_id",
            "review",
            "purchases",
        ]


class FeedEntrySerializer(serializers.ModelSerializer):
    """Serializer for feed entries that can reference different content types"""

    id = serializers.IntegerField()
    content_type = serializers.SerializerMethodField()
    content_object = serializers.SerializerMethodField()
    created_date = serializers.DateTimeField()
    action_date = serializers.DateTimeField()
    action = serializers.CharField()
    author = serializers.SerializerMethodField()
    metrics = serializers.SerializerMethodField()
    hot_score_v2 = serializers.IntegerField()
    hot_score_breakdown = serializers.SerializerMethodField()
    external_metadata = serializers.SerializerMethodField()
    recommendation_id = serializers.SerializerMethodField()
    adjusted_score = serializers.SerializerMethodField()

    class Meta:
        model = FeedEntry
        fields = [
            "id",
            "content_type",
            "content_object",
            "created_date",
            "action_date",
            "action",
            "author",
            "metrics",
            "hot_score_v2",
            "hot_score_breakdown",
            "external_metadata",
            "recommendation_id",
            "pdf_copyright_allows_display",
            "adjusted_score",
        ]

    def get_author(self, obj):
        """Return author data only if feed entry has an associated user"""
        if obj.user and hasattr(obj.user, "author_profile"):
            return SimpleAuthorSerializer(obj.user.author_profile).data
        return None

    def get_metrics(self, obj):
        """Return metrics with adjusted_score included."""
        metrics = dict(obj.metrics or {})
        base_votes = metrics.get("votes", 0)
        external_metrics = metrics.get("external", {})
        metrics["adjusted_score"] = calculate_adjusted_score(
            base_votes, external_metrics
        )
        return metrics

    def get_adjusted_score(self, obj):
        """Return adjusted_score (also available inside metrics)."""
        return self.get_metrics(obj).get("adjusted_score", 0)

    def get_hot_score_breakdown(self, obj):
        """Return hot score breakdown if explicitly requested via query param."""
        request = self.context.get("request")
        if not request:
            return None

        # Only include if explicitly requested
        include = request.query_params.get("include_hot_score_breakdown", "false")
        if include.lower() != "true":
            return None

        if hasattr(obj, "hot_score_breakdown_v2") and obj.hot_score_breakdown_v2:
            return obj.hot_score_breakdown_v2.breakdown_data
        return None

    def get_external_metadata(self, obj):
        """
        Return external_metadata from Paper if content is a Paper.
        Returns None for non-paper content.
        """
        # Tested before reading the item so non-paper entries never pay for a
        # generic-key fetch.
        if obj.content_type.model != "paper":
            return None
        return getattr(obj.item, "external_metadata", None)

    # Known preprint sources for journal fallback
    PREPRINT_SOURCES = {"medrxiv", "biorxiv", "chemrxiv", "arxiv"}

    def get_content_object(self, obj):
        if obj.content == {}:
            # Serialize if serialized content is not already present
            return serialize_feed_item(obj.item, obj.content_type)

        content = obj.content

        if obj.content_type.model == "researchhubpost":
            content = self._remove_unapproved_grant_applications(content)

        # Shim #1: temporary shim to ensure we have a journal set for as many
        # papers as possible until we get to the bottom of why some papers
        # don't have journal properly set.
        # Shim #2: If journal is set but not a known preprint source,
        # fetch journal from unified document.
        if obj.content_type.model == "paper":
            journal = content.get("journal")
            journal_slug = (
                journal.get("slug", "").lower() if isinstance(journal, dict) else None
            )
            needs_journal_shim = journal is None or (
                journal_slug not in self.PREPRINT_SOURCES
            )

            if needs_journal_shim:
                journal_hub = obj.unified_document.get_journal()
                if journal_hub:
                    content = {
                        **content,
                        "journal": {
                            "id": journal_hub.id,
                            "name": journal_hub.name,
                            "slug": journal_hub.slug,
                            "image": (
                                journal_hub.hub_image.url
                                if journal_hub.hub_image
                                else None
                            ),
                        },
                    }

            if "primary_image" not in content:
                content["primary_image"] = None
            if "primary_image_thumbnail" not in content:
                content["primary_image_thumbnail"] = None

        return content

    @staticmethod
    def _remove_unapproved_grant_applications(content):
        if not isinstance(content, dict):
            return content

        grant = content.get("grant")
        if not isinstance(grant, dict):
            return content

        applications = grant.get("applications")
        if not isinstance(applications, list) or not applications:
            return content

        proposal_post_ids = {
            app.get("preregistration_post_id")
            for app in applications
            if isinstance(app, dict) and app.get("preregistration_post_id")
        }
        approved_post_ids = (
            set(
                ResearchhubPost.objects.filter(
                    id__in=proposal_post_ids,
                    document_type=PREREGISTRATION,
                    unified_document__status=ResearchhubUnifiedDocument.APPROVED,
                    unified_document__is_removed=False,
                ).values_list("id", flat=True)
            )
            if proposal_post_ids
            else set()
        )
        filtered_applications = [
            app
            for app in applications
            if isinstance(app, dict)
            and app.get("preregistration_post_id") in approved_post_ids
        ]
        if len(filtered_applications) == len(applications):
            return content

        filtered_grant = {**grant, "applications": filtered_applications}
        if "application_count" in filtered_grant:
            filtered_grant["application_count"] = len(filtered_applications)
        return {**content, "grant": filtered_grant}

    def get_content_type(self, obj):
        return obj.content_type.model.upper()

    def get_recommendation_id(self, obj):
        return self.context.get("recommendation_id")


class UserActivityQuerySerializer(serializers.Serializer):
    """Validate query parameters for the user activity feed."""

    user_id = serializers.IntegerField(min_value=1, required=False)


class AuthorActivityQuerySerializer(serializers.Serializer):
    """Validate query parameters for the author profile activity feed."""

    author_id = serializers.IntegerField(min_value=1)


ASSESSED_REVIEWS_ATTR = "assessed_reviews"
# Enough for a preview of who reviewed the work; review_metrics carries the count.
RELATED_WORK_REVIEWERS = 3


def assessed_reviews_queryset():
    """A document's assessed peer reviews, oldest first, with their authors.

    Counts the reviews ``ResearchhubUnifiedDocument.get_review_details`` does:
    assessed by the foundation, not removed, and left as a comment that hasn't
    been removed either.
    """
    active_comment = RhCommentModel.objects.filter(
        id=OuterRef("object_id"), is_removed=False
    )
    return (
        Review.objects.filter(
            is_removed=False,
            is_assessed=True,
            content_type=ContentType.objects.get_for_model(RhCommentModel),
        )
        .filter(Exists(active_comment))
        # `userverification` is read by the reviewer's `is_verified`.
        .select_related("created_by__author_profile", "created_by__userverification")
        .order_by("created_date", "id")
    )


def assessed_reviews_prefetch(lookup: str = "unified_document__reviews") -> Prefetch:
    """Prefetch a document's assessed peer reviews onto ``assessed_reviews``."""
    return Prefetch(
        lookup, queryset=assessed_reviews_queryset(), to_attr=ASSESSED_REVIEWS_ATTR
    )


class RelatedWorkSerializer(serializers.Serializer):
    """Slim unified-document payload for activity feed related_work."""

    document_type = serializers.CharField()
    unified_document_id = serializers.IntegerField(source="id")
    id = serializers.SerializerMethodField()
    slug = serializers.SerializerMethodField()
    title = serializers.SerializerMethodField()
    image_url = serializers.SerializerMethodField()
    created_date = serializers.SerializerMethodField()
    created_by = serializers.SerializerMethodField()
    authors = serializers.SerializerMethodField()
    grant = serializers.SerializerMethodField()
    fundraise = serializers.SerializerMethodField()
    funding_mechanism = serializers.SerializerMethodField()
    metrics = serializers.SerializerMethodField()
    review_metrics = serializers.SerializerMethodField()
    assessed_reviews = serializers.SerializerMethodField()

    _OPTIONAL_FIELDS = (
        "authors",
        "grant",
        "fundraise",
        "funding_mechanism",
        "review_metrics",
        "assessed_reviews",
    )

    @staticmethod
    def _first_prefetched(relation):
        items = list(relation.all())
        return items[0] if items else None

    def _get_content(self, unified_document):
        if unified_document.document_type == PAPER:
            return getattr(unified_document, "paper", None)
        if hasattr(unified_document, "posts"):
            return self._first_prefetched(unified_document.posts)
        return None

    def get_id(self, unified_document):
        content = self._get_content(unified_document)
        return content.id if content else None

    def get_slug(self, unified_document):
        content = self._get_content(unified_document)
        if not content:
            return None
        if unified_document.document_type == PAPER:
            return content.slug or None
        return content.slug

    def get_title(self, unified_document):
        content = self._get_content(unified_document)
        if not content:
            return None
        if unified_document.document_type == PAPER:
            return content.title or content.paper_title
        return content.title

    def get_image_url(self, unified_document):
        content = self._get_content(unified_document)
        return content.get_image_url() if content else None

    def get_created_date(self, unified_document):
        content = self._get_content(unified_document)
        return content.created_date if content else None

    def get_created_by(self, unified_document):
        content = self._get_content(unified_document)
        if not content:
            return None

        if unified_document.document_type == PAPER:
            uploaded_by = content.uploaded_by
            author_profile = (
                getattr(uploaded_by, "author_profile", None) if uploaded_by else None
            )
        else:
            author_profile = None
            if content.created_by:
                author_profile = getattr(content.created_by, "author_profile", None)

        if not author_profile:
            return None

        return SlimAuthorSerializer(author_profile).data

    def get_authors(self, unified_document):
        content = self._get_content(unified_document)
        if not content:
            return None

        authors = (
            content.authors.all()
            if unified_document.document_type == PAPER
            else content.ordered_authors
        )
        if not authors:
            return None

        return SimpleAuthorSerializer(authors, many=True).data

    def get_metrics(self, unified_document):
        """Votes/score for the related document."""
        content = self._get_content(unified_document)
        votes = 0 if content is None else (getattr(content, "score", 0) or 0)
        return {
            "votes": votes,
            "adjusted_score": calculate_adjusted_score(votes, {}),
        }

    @staticmethod
    def _assessed_reviews(unified_document):
        """The document's assessed reviews: from ``assessed_reviews_prefetch`` when
        the queryset carries it, and otherwise read once and kept the same way."""
        reviews = getattr(unified_document, ASSESSED_REVIEWS_ATTR, None)
        if reviews is None:
            reviews = list(
                assessed_reviews_queryset().filter(unified_document=unified_document)
            )
            setattr(unified_document, ASSESSED_REVIEWS_ATTR, reviews)
        return reviews

    def get_review_metrics(self, unified_document):
        """Average score and count of the work's assessed peer reviews, if any.

        Like ``get_review_details``, every review counts, while the average skips
        the ones without a score or kept out of it (and is 0 when none is left).
        """
        reviews = self._assessed_reviews(unified_document)
        if not reviews:
            return None
        scores = [
            review.score
            for review in reviews
            if review.counts_in_score and review.score is not None
        ]
        avg = sum(scores) / len(scores) if scores else 0
        return {"avg": avg, "count": len(reviews)}

    def get_assessed_reviews(self, unified_document):
        """The first few scored assessed reviews and who wrote them, if any."""
        scored = [
            review
            for review in self._assessed_reviews(unified_document)
            if review.score is not None
        ]
        reviews = scored[:RELATED_WORK_REVIEWERS]
        if not reviews:
            return None
        return SimpleReviewSerializer(reviews, many=True).data

    def get_grant(self, unified_document):
        if unified_document.document_type != GRANT:
            return None
        if not hasattr(unified_document, "grants"):
            return None

        grant = self._first_prefetched(unified_document.grants)
        if not grant:
            return None

        num_applicants = getattr(grant, "num_applicants", None)
        if num_applicants is None:
            num_applicants = grant.applications.count()

        try:
            pool = grant.funding_pool
        except ObjectDoesNotExist:
            funding_pool = None
        else:
            funding_pool = DynamicFundingPoolSerializer(
                pool,
                context=self.context,
                _include_fields=(
                    "id",
                    "amount_holding",
                    "amount_distributed",
                    "amount_raised",
                    "status",
                    "accepts_daf",
                ),
            ).data

        return {
            "status": grant.status,
            "amount": _grant_amount(grant),
            "organization": grant.organization,
            "application_count": num_applicants,
            "funding_pool": funding_pool,
        }

    def get_fundraise(self, unified_document):
        if unified_document.document_type != PREREGISTRATION:
            return None
        if not hasattr(unified_document, "fundraises"):
            return None

        fundraise = self._first_prefetched(unified_document.fundraises)
        if not fundraise:
            return None

        usd_goal = float(fundraise.goal_amount)
        try:
            rsc_goal = RscExchangeRate.usd_to_rsc(usd_goal)
        except AttributeError:
            rsc_goal = None

        return {
            "id": fundraise.id,
            "status": fundraise.status,
            "goal_amount": {"usd": usd_goal, "rsc": rsc_goal},
            "amount_raised": {
                "usd": fundraise.get_amount_raised(currency=USD),
                "rsc": fundraise.get_amount_raised(currency=RSC),
            },
            "start_date": fundraise.start_date,
            "end_date": fundraise.end_date,
        }

    def get_funding_mechanism(self, unified_document):
        """The RFP type for a proposal, from its first grant application."""
        if unified_document.document_type != PREREGISTRATION:
            return None
        post = self._get_content(unified_document)
        if post is None:
            return None
        application = self._first_prefetched(post.grant_applications)
        if application is None:
            return None
        return application.grant.funding_mechanism

    def to_representation(self, unified_document):
        if self._get_content(unified_document) is None:
            return None

        data = super().to_representation(unified_document)
        for field in self._OPTIONAL_FIELDS:
            if data.get(field) is None:
                data.pop(field, None)
        return data

    @classmethod
    def serialize(cls, unified_document, context=None):
        if unified_document is None:
            return None

        if context is not None:
            cache = context.setdefault("related_work_cache", {})
            cache_key = unified_document.id
            if cache_key in cache:
                return cache[cache_key]
            result = cls(context=context).to_representation(unified_document)
            cache[cache_key] = result
            return result

        return cls(context=context or {}).to_representation(unified_document)


def _serialize_feed_entry_nonprofit(feed_entry):
    """Return the nonprofit linked to the entry's fundraise, when present."""
    unified_document = feed_entry.unified_document
    if not unified_document or not hasattr(unified_document, "fundraises"):
        return None

    fundraise = next(iter(unified_document.fundraises.all()), None)
    if fundraise is None:
        return None

    link = next(iter(fundraise.nonprofit_links.all()), None)
    if link is None:
        return None

    nonprofit = link.nonprofit
    return {
        "id": nonprofit.id,
        "name": nonprofit.name,
        "ein": nonprofit.ein,
        "endaoment_org_id": nonprofit.endaoment_org_id,
        "base_wallet_address": nonprofit.base_wallet_address,
    }


class ActivityFeedEntrySerializer(FeedEntrySerializer):
    """Activity feed entry.

    ``author`` credits a work to its lead bylined author rather than to
    whoever published it, so a registered report a moderator publishes is
    attributed to the report's author. Comments, tips, and contributions stay
    attributed to the member who made them.

    ``nonprofit`` is the canonical receiving-organization field for proposal
    activity. It is populated from the fundraise linked to the entry's unified
    document and is otherwise null.
    """

    related_work = serializers.SerializerMethodField()
    nonprofit = serializers.SerializerMethodField()

    class Meta(FeedEntrySerializer.Meta):
        fields = FeedEntrySerializer.Meta.fields + ["related_work", "nonprofit"]

    def get_related_work(self, obj):
        return RelatedWorkSerializer.serialize(obj.unified_document, self.context)

    def get_author(self, obj):
        """Return the work's lead bylined author, or its publisher if unbylined."""
        if obj.content_type.model == "researchhubpost":
            related = self.get_related_work(obj)
            authors = related.get("authors") if related else None
            if authors:
                return authors[0]
        return super().get_author(obj)

    def get_metrics(self, obj):
        related = RelatedWorkSerializer.serialize(obj.unified_document, self.context)
        if related and related.get("metrics") is not None:
            return related["metrics"]
        return super().get_metrics(obj)

    def get_nonprofit(self, obj):
        return _serialize_feed_entry_nonprofit(obj)

    def get_content_object(self, obj):
        content = _slim_activity_content(super().get_content_object(obj))
        if _is_reply_in_review_thread(content, self._review_thread_ids()):
            content["in_review_thread"] = True
        return content

    def _review_thread_ids(self):
        """The threads on this page that a peer review starts, read once per page.

        A reply quotes only its own parent, so a reply three levels under a review
        can't tell it is in one; clients send it to the work's Reviews tab by this.
        """
        if getattr(self, "_review_threads", None) is None:
            page = self.parent.instance if self.parent is not None else [self.instance]
            thread_ids = {
                entry.content.get("thread_id")
                for entry in page or []
                if isinstance(getattr(entry, "content", None), dict)
                and entry.content.get("thread_id")
            }
            self._review_threads = (
                set(
                    RhCommentModel.objects.filter(
                        thread_id__in=thread_ids,
                        parent__isnull=True,
                        comment_type__in=REVIEW_COMMENT_TYPES,
                    ).values_list("thread_id", flat=True)
                )
                if thread_ids
                else set()
            )
        return self._review_threads


# The parent comment, as activity cards quote it: who wrote it, its text and the
# text's format, and its type (cards say "Replied to a peer review" from it).
# Cards show only the comment replied to, never the ones above it.
ACTIVITY_PARENT_COMMENT_FIELDS = (
    "id",
    "author",
    "comment_content_json",
    "comment_content_type",
    "comment_type",
)


def _without_review_list(work):
    """A serialized post or paper without ``reviews``, its list of every review."""
    return {key: value for key, value in work.items() if key != "reviews"}


def _quoted_parent(parent):
    """The comment a reply is to, cut down to ``ACTIVITY_PARENT_COMMENT_FIELDS``.

    Leaves out its own ``parent_comment``, and with it the rest of the thread, as
    well as the post, fundraise and reviews that every parent repeats.
    """
    return {key: parent[key] for key in ACTIVITY_PARENT_COMMENT_FIELDS if key in parent}


def _is_reply_in_review_thread(content, review_thread_ids):
    """Whether a comment entry is a reply somewhere under a peer review."""
    return (
        isinstance(content, dict)
        and content.get("thread_id") in review_thread_ids
        and content.get("comment_type") not in REVIEW_COMMENT_TYPES
    )


def _slim_activity_content(content):
    """An activity entry's ``content_object`` without data its clients don't read.

    1. A post (or paper) entry's content object is the work itself: its
       ``reviews`` list is dropped.
    2. A comment entry carries the work it is on as ``post`` (or ``paper``):
       that work's ``reviews`` list is dropped too. The comment's own ``review``,
       which a peer review's score is on, is kept.
    3. A reply's ``parent_comment`` keeps only what cards quote (see
       ``_quoted_parent``).

    Clients read a work's rating from ``related_work.review_metrics`` and its
    first few assessed reviewers from ``related_work.assessed_reviews``; the
    dropped lists held every review, assessed or not.

    Paper content only reaches the moderators' hidden-entries list: the public
    activity feed leaves papers out.

    Returns new dicts; the content stored on the feed entry is not modified.
    """
    if not isinstance(content, dict):
        return content

    slim = _without_review_list(content)  # 1.

    for work_key in ("post", "paper"):  # 2.
        if isinstance(slim.get(work_key), dict):
            slim[work_key] = _without_review_list(slim[work_key])

    if isinstance(slim.get("parent_comment"), dict):  # 3.
        slim["parent_comment"] = _quoted_parent(slim["parent_comment"])

    return slim


def serialize_feed_metrics(item, item_content_type):
    """
    Serialize metrics for a feed item based on its content type.
    """
    metrics = {}
    if hasattr(item, "score"):
        metrics["votes"] = getattr(item, "score", 0)

    if hasattr(item, "get_discussion_count"):
        metrics["replies"] = item.get_discussion_count()

    if hasattr(item, "children_count"):
        metrics["replies"] = getattr(item, "children_count", 0)

    if item_content_type == ContentType.objects.get_for_model(
        Paper
    ) or item_content_type == ContentType.objects.get_for_model(ResearchhubPost):
        if hasattr(item, "unified_document") and item.unified_document is not None:
            metrics["review_metrics"] = item.unified_document.get_review_details()
        if hasattr(item, "citations"):
            metrics["citations"] = item.citations

    # Include external metrics (X/Twitter data, etc.) for Papers
    if (
        item_content_type == ContentType.objects.get_for_model(Paper)
        and hasattr(item, "external_metadata")
        and item.external_metadata
    ):
        external_metrics = item.external_metadata.get("metrics", {})
        if external_metrics:
            metrics["external"] = external_metrics

    return metrics


def serialize_feed_item(feed_item, item_content_type):
    """
    Serialize an item to JSON based on its content type.

    Returns:
        The serialized JSON for the item or None if no serializer is found
    """
    if feed_item is None:
        return None

    match item_content_type.model:
        case "paper":
            return PaperSerializer(feed_item).data
        case "researchhubpost":
            return PostSerializer(feed_item).data
        case "rhcommentmodel":
            return CommentSerializer(feed_item).data
        case "purchase" | "usdfundraisecontribution":
            return FundraiseContributionContentSerializer(feed_item).data
        case "fundingactivity":
            return FundingActivityContentSerializer(feed_item).data
        case "fundraise":
            return FundraiseCompletedContentSerializer(feed_item).data
        case _:
            return None


class FundingFeedEntrySerializer(FeedEntrySerializer):
    """Serializer for funding feed entries"""

    is_nonprofit = serializers.SerializerMethodField()
    nonprofit = serializers.SerializerMethodField()
    associated_grants = serializers.SerializerMethodField()

    class Meta:
        model = FeedEntry
        fields = FeedEntrySerializer.Meta.fields + [
            "is_nonprofit",
            "nonprofit",
            "associated_grants",
        ]

    def get_nonprofit(self, obj):
        return _serialize_feed_entry_nonprofit(obj)

    def get_is_nonprofit(self, obj):
        return self.get_nonprofit(obj) is not None

    def get_associated_grants(self, obj):
        if not obj.item or not hasattr(obj.item, "grant_applications"):
            return []

        associated_grants = []
        for app in obj.item.grant_applications.all():
            num_applicants = getattr(app.grant, "num_applicants", None)
            if num_applicants is None:
                num_applicants = app.grant.applications.with_approved_proposal().count()

            associated_grants.append(
                {
                    "id": app.grant.id,
                    "organization": app.grant.organization,
                    "short_title": app.grant.short_title,
                    "amount": str(app.grant.amount),
                    "currency": app.grant.currency,
                    "description": app.grant.description,
                    "status": app.grant.status,
                    "funding_mechanism": app.grant.funding_mechanism,
                    "image": self._get_grant_image(app.grant),
                    "num_applicants": num_applicants,
                }
            )
        return associated_grants

    @staticmethod
    def _get_grant_image(grant):
        post = grant.unified_document.posts.first()
        return post.get_image_url() if post else None


class GrantFeedEntrySerializer(FeedEntrySerializer):
    """Serializer for grant feed entries"""

    class Meta:
        model = FeedEntry
        fields = FeedEntrySerializer.Meta.fields


MODERATOR_GRANT_FEED_ITEM_FIELDS = (
    "id",
    "status",
    "amount",
    "currency",
    "organization",
    "short_title",
    "description",
    "start_date",
    "end_date",
    "is_expired",
    "is_active",
    "created_by",
    "contacts",
    "post_id",
    "funding_pool",
)
MODERATOR_GRANT_FEED_USER_FIELDS = (
    "id",
    "author_profile",
    "first_name",
    "last_name",
)


class ModeratorFeedEntrySerializer(FeedEntrySerializer):
    """Feed entry serializer for moderator-only feeds."""

    risk_score = serializers.SerializerMethodField()

    class Meta:
        model = FeedEntry
        fields = FeedEntrySerializer.Meta.fields + ["risk_score"]

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        requester = getattr(self.context.get("request"), "user", None)
        if not (requester and getattr(requester, "moderator", False)):
            self.fields.pop("risk_score", None)

    def get_content_object(self, obj):
        if obj.content == {} and obj.content_type.model == "grant":
            serializer = DynamicGrantSerializer(
                obj.item,
                context=self._build_grant_context(),
                _include_fields=MODERATOR_GRANT_FEED_ITEM_FIELDS,
            )
            return {
                **serializer.data,
                **self._get_grant_post_data(obj.item),
            }

        return super().get_content_object(obj)

    @staticmethod
    def _get_grant_post_data(grant):
        post = grant.unified_document.posts.first()
        if not post:
            return {
                "title": "",
                "slug": "",
                "type": None,
                "image_url": None,
                "renderable_text": "",
                "unified_document_id": grant.unified_document_id,
            }

        renderable_text = post.renderable_text[:255]
        if len(post.renderable_text) > 255:
            renderable_text += "..."

        return {
            "title": post.title,
            "slug": post.slug,
            "type": post.document_type,
            "image_url": post.get_image_url(),
            "renderable_text": renderable_text,
            "unified_document_id": post.unified_document_id,
        }

    def _build_grant_context(self):
        context = dict(self.context)
        context.setdefault(
            "pch_dgs_get_created_by",
            {"_include_fields": MODERATOR_GRANT_FEED_USER_FIELDS},
        )
        context.setdefault(
            "pch_dgs_get_contacts",
            {"_include_fields": MODERATOR_GRANT_FEED_USER_FIELDS},
        )
        return context

    def get_risk_score(self, obj: FeedEntry) -> int | None:
        """Return the author's risk score, falling back to the default."""
        if not obj.user_id:
            return None
        scores = self.context.get("risk_score_by_user_id") or {}
        return scores.get(obj.user_id, DEFAULT_SCORE)


def _get_first_namespace_hub(obj: Any, hub_namespace: Hub.Namespace) -> Hub | None:
    """
    Return the namespace hub of the unified document associated with the given object,
    if it exists.
    """
    if hasattr(obj, "unified_document") and obj.unified_document:
        hub = obj.unified_document.hubs.filter(namespace=hub_namespace).first()
        if hub:
            return hub
    return None


class FeaturedItemSerializer(serializers.ModelSerializer):
    """A featured RFP or proposal, with what the moderator page shows for it."""

    type = serializers.CharField(source="item_type", read_only=True)
    post_id = serializers.SerializerMethodField()
    slug = serializers.SerializerMethodField()
    title = serializers.SerializerMethodField()
    image_url = serializers.SerializerMethodField()
    organization = serializers.SerializerMethodField()

    class Meta:
        model = FeaturedItem
        fields = [
            "id",
            "type",
            "position",
            "unified_document_id",
            "post_id",
            "slug",
            "title",
            "image_url",
            "organization",
        ]
        read_only_fields = fields

    @staticmethod
    def _post(item: FeaturedItem) -> ResearchhubPost | None:
        posts = item.unified_document.posts.all()
        return posts[0] if posts else None

    def get_post_id(self, item: FeaturedItem) -> int | None:
        post = self._post(item)
        return post.id if post else None

    def get_slug(self, item: FeaturedItem) -> str | None:
        post = self._post(item)
        return post.slug if post else None

    def get_title(self, item: FeaturedItem) -> str | None:
        post = self._post(item)
        return post.title if post else None

    def get_image_url(self, item: FeaturedItem) -> str | None:
        post = self._post(item)
        return post.get_image_url() if post else None

    def get_organization(self, item: FeaturedItem) -> str | None:
        """The RFP's organization, or the proposal author's name."""
        if item.item_type == FeaturedItem.RFP:
            grants = item.unified_document.grants.all()
            return grants[0].organization if grants else None
        post = self._post(item)
        if post is None or post.created_by is None:
            return None
        user = post.created_by
        return f"{user.public_first_name} {user.public_last_name}".strip() or None
