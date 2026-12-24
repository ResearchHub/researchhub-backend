import logging
from collections.abc import Callable

from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Count
from rest_framework.serializers import (
    CharField,
    IntegerField,
    JSONField,
    ListField,
    ModelSerializer,
    Serializer,
    SerializerMethodField,
    ValidationError,
)

from ai_peer_review.models import ProposalReview
from ai_peer_review.serializers import ProposalReviewSerializer
from discussion.models import Vote
from discussion.serializers import (
    DynamicVoteSerializer,  # Import is needed for discussion serializer imports
    GenericReactionSerializerMixin,
)
from note.models import parse_note_json
from purchase.models import GrantApplication, Purchase
from purchase.serializers.post_funding_context import post_funding_context
from researchhub.serializers import (
    DynamicModelFieldSerializer,
    ModeratedDocumentStatusSerializerMixin,
)
from researchhub_document.models import ResearchhubPost
from researchhub_document.permissions import HasDocumentEditingPermission
from researchhub_document.related_models.constants.document_type import (
    PREREGISTRATION,
    REGISTERED_REPORT,
)
from researchhub_document.services.unified_document_share_link_service import (
    get_shared_unified_document_id,
)
from review.serializers.review_serializer import DynamicReviewSerializer
from user.serializers import (
    AuthorSerializer,
    DynamicAuthorSerializer,
    DynamicUserSerializer,
    UserSerializer,
)
from utils.http import get_user_from_request

logger = logging.getLogger(__name__)


class RegisteredReportPublishSerializer(Serializer):
    """Validate a registered report publish request."""

    note_id = IntegerField()
    proposal_id = IntegerField()
    title = CharField()
    renderable_text = CharField()
    full_src = CharField()
    full_json = JSONField()
    authors = ListField(child=IntegerField(), required=False)
    editor_type = CharField(required=False, allow_blank=True, allow_null=True)
    image = CharField(required=False, allow_blank=True, allow_null=True)
    preview_img = CharField(required=False, allow_blank=True, allow_null=True)

    def validate_full_json(self, value: object) -> dict[str, object]:
        """Return the required editor JSON document as an object."""
        document = parse_note_json(value)
        if document is None:
            raise ValidationError("full_json must be a JSON object.")
        return document


class ResearchhubPostSitemapSerializer(ModelSerializer):
    """Just the fields a sitemap URL needs, so listing posts reads no bodies."""

    class Meta:
        model = ResearchhubPost
        fields = ["id", "slug", "updated_date"]
        read_only_fields = fields


class ResearchhubPostSerializer(
    ModelSerializer,
    GenericReactionSerializerMixin,
    ModeratedDocumentStatusSerializerMixin,
):
    class Meta:
        model = ResearchhubPost
        fields = [
            *GenericReactionSerializerMixin.EXPOSABLE_FIELDS,
            "authors",
            "id",
            "created_by",
            "created_date",
            "discussion_count",
            "document_type",
            "doi",
            "editor_type",
            "full_markdown",
            "fundraise",
            "grant",
            "grants",
            "id",
            "image",
            "image_url",
            "is_latest_version",
            "is_removed",
            "is_root_version",
            "note_id",
            "peer_reviews",
            "post_src",
            "preview_img",
            "registered_report_id",
            "renderable_text",
            "reviewed_by",
            "reviewed_date",
            "slug",
            "status",
            "title",
            "unified_document_id",
            "unified_document",
            "version_number",
            "updated_date",
            "bounty_type",
        ]
        read_only_fields = [
            *GenericReactionSerializerMixin.READ_ONLY_FIELDS,
            "authors",
            "id",
            "created_by",
            "created_date",
            "discussion_count",
            "grants",
            "image_url",
            "is_latest_version",
            "is_root_version",
            "note_id",
            "post_src",
            "unified_document_id",
            "version_number",
            "is_removed",
            "updated_date",
        ]

    # GenericReactionSerializerMixin
    user_flag = SerializerMethodField()

    # local
    authors = SerializerMethodField()
    created_by = SerializerMethodField(method_name="get_created_by")
    peer_reviews = SerializerMethodField()
    full_markdown = SerializerMethodField(method_name="get_full_markdown")
    fundraise = SerializerMethodField()
    grant = SerializerMethodField()
    grants = SerializerMethodField()
    image = CharField(write_only=True, required=False, allow_null=True)
    image_url = SerializerMethodField()
    is_removed = SerializerMethodField()
    note_id = SerializerMethodField()
    post_src = SerializerMethodField(method_name="get_post_src")
    registered_report_id = SerializerMethodField()
    unified_document = SerializerMethodField()
    unified_document_id = SerializerMethodField(method_name="get_unified_document_id")

    def get_authors(self, post):
        # Posts created before the ELN release have no credited authors.
        authors = post.ordered_authors or [post.created_by.author_profile]
        return [
            self._serialize_once(
                "author",
                author.id,
                lambda author=author: (
                    AuthorSerializer(author, context=self.context).data
                ),
            )
            for author in authors
        ]

    def _serialize_once(self, kind: str, pk: int, serialize: Callable[[], dict]):
        """Serialize a person once per response.

        Each one takes several queries, and a listing repeats the same few
        people on every post.
        """
        people = self.__dict__.setdefault("_serialized_people", {})
        if (kind, pk) not in people:
            people[kind, pk] = serialize()
        return people[kind, pk]

    def get_post_src(self, instance):
        try:
            return instance.discussion_src.url
        except Exception:
            return None

    def get_created_by(self, instance):
        return self._serialize_once(
            "user",
            instance.created_by_id,
            lambda: UserSerializer(instance.created_by, read_only=True).data,
        )

    def get_image_url(self, instance):
        return instance.get_image_url()

    def get_is_removed(self, instance):
        unified_document = instance.unified_document
        return unified_document.is_removed

    def get_note_id(self, post: ResearchhubPost) -> int | None:
        if post.note_id is None:
            return None
        user = get_user_from_request(self.context)
        if not HasDocumentEditingPermission.can_edit_post(post, user):
            return None
        return post.note_id

    def get_fundraise(self, post: ResearchhubPost) -> dict | None:
        return self._get_funding(post).get("fundraise")

    def get_grant(self, post: ResearchhubPost) -> dict | None:
        return self._get_funding(post).get("grant")

    def _get_funding(self, post: ResearchhubPost) -> dict:
        """Serialize the post's grant and fundraise once for both fields."""
        from researchhub_document.serializers import DynamicUnifiedDocumentSerializer

        cache = self.__dict__.setdefault("_funding_by_post_id", {})
        if post.id not in cache:
            unified_document = post.unified_document
            fields = [
                field
                for field, present in (
                    ("fundraise", getattr(post, "has_fundraise", True)),
                    ("grant", getattr(post, "has_grant", True)),
                )
                if present
            ]
            cache[post.id] = (
                DynamicUnifiedDocumentSerializer(
                    unified_document,
                    _include_fields=fields,
                    context=post_funding_context(self.context),
                ).data
                if unified_document is not None and fields
                else {}
            )
        return cache[post.id]

    def get_registered_report_id(self, post: ResearchhubPost) -> int | None:
        """Return the visible registered report identifier for a proposal."""
        if post.document_type != PREREGISTRATION or post.journey_id is None:
            return None

        if hasattr(post, "registered_report_id"):
            return post.registered_report_id

        user = get_user_from_request(self.context)
        return (
            ResearchhubPost.objects.visible_to(user)
            .filter(
                document_type=REGISTERED_REPORT,
                journey_id=post.journey_id,
            )
            .order_by("id")
            .values_list("id", flat=True)
            .first()
        )

    def get_unified_document_id(self, instance):
        unified_document = instance.unified_document
        return instance.unified_document.id if unified_document is not None else None

    def get_unified_document(self, obj):
        from researchhub_document.serializers import DynamicUnifiedDocumentSerializer

        serializer = DynamicUnifiedDocumentSerializer(
            obj.unified_document,
            _include_fields=[
                "id",
                "reviews",
                "title",
                "documents",
                "slug",
                "is_removed",
                "is_public",
                "document_type",
                "created_by",
            ],
            context={
                # Thread the request through so the nested post-visibility
                # guard (DynamicPostSerializer.to_representation) evaluates the
                # actual viewer instead of treating the request as anonymous.
                "request": self.context.get("request"),
                "doc_duds_get_created_by": {
                    "_include_fields": [
                        "id",
                        "author_profile",
                    ]
                },
                "usr_dus_get_author_profile": {
                    "_include_fields": [
                        "id",
                        "first_name",
                        "last_name",
                        "profile_image",
                    ]
                },
                "doc_duds_get_documents": {
                    "_include_fields": [
                        "id",
                        "title",
                        "slug",
                        "paper_title",
                    ]
                },
            },
            many=False,
        )

        return serializer.data

    def get_full_markdown(self, instance):
        return instance.get_full_markdown()

    def get_grants(self, post):
        if post.document_type != PREREGISTRATION:
            return []

        unified_document = post.unified_document
        if unified_document is None:
            return []

        reviews_by_grant_id = {}
        prefetched_reviews = getattr(
            unified_document, "_prefetched_objects_cache", {}
        ).get("proposal_reviews")
        if prefetched_reviews is not None:
            for review in prefetched_reviews:
                if review.grant_id is not None:
                    reviews_by_grant_id[review.grant_id] = review
        else:
            for review in ProposalReview.objects.filter(
                unified_document=unified_document,
                grant__isnull=False,
            ):
                reviews_by_grant_id[review.grant_id] = review

        ud_id = unified_document.id
        applications = list(post.grant_applications.all())
        grant_ids = {app.grant_id for app in applications}

        grant_post_by_ud = {}
        for p in ResearchhubPost.objects.filter(
            unified_document_id__in={
                app.grant.unified_document_id for app in applications
            }
        ).order_by("id"):
            grant_post_by_ud.setdefault(p.unified_document_id, p)
        applicant_counts = (
            dict(
                GrantApplication.objects.with_approved_proposal()
                .filter(grant_id__in=grant_ids)
                .values_list("grant_id")
                .annotate(count=Count("id"))
            )
            if grant_ids
            else {}
        )

        out = []
        for application in applications:
            grant = application.grant
            review = reviews_by_grant_id.get(grant.id)
            ai_peer_review = (
                ProposalReviewSerializer(review, context=self.context).data
                if review is not None
                else None
            )

            grant_post = grant_post_by_ud.get(grant.unified_document_id)
            out.append(
                {
                    "id": grant.id,
                    "short_title": grant.short_title,
                    "status": grant.status,
                    "organization": grant.organization,
                    "amount": str(grant.amount),
                    "currency": grant.currency,
                    "post_id": grant_post.id if grant_post else None,
                    "image_url": self._get_grant_image(grant_post),
                    "title": grant_post.title if grant_post else None,
                    "applicant_count": applicant_counts.get(grant.id, 0),
                    "application_visibility": grant.application_visibility,
                    "funding_mechanism": grant.funding_mechanism,
                    "accepts_daf": grant.accepts_daf,
                    "application_id": application.id,
                    "created_by": {"id": grant.created_by_id},
                    "funding_pool": self._serialize_grant_funding_pool(grant),
                    "proposal": {
                        "unified_document_id": ud_id,
                        "ai_peer_review": ai_peer_review,
                        "application_id": application.id,
                    },
                }
            )
        return out

    def _serialize_grant_funding_pool(self, grant):
        """Expose pool holding/distributed/raised on nested grants[]."""
        from purchase.serializers.funding_pool_serializer import (
            FUNDING_POOL_AMOUNT_FIELDS,
            DynamicFundingPoolSerializer,
        )

        try:
            pool = grant.funding_pool
        except ObjectDoesNotExist:
            return None

        # Always use the amount-only shape. Retrieve installs
        # FUNDING_POOL_WITH_CONTRIBUTORS_CONTEXT under pch_dgs_get_funding_pool
        # for the post's own grant pool; reading that key here would serialize
        # contributors for every pool in grants[].
        return DynamicFundingPoolSerializer(
            pool,
            context=self.context,
            _include_fields=FUNDING_POOL_AMOUNT_FIELDS,
        ).data

    @staticmethod
    def _get_grant_image(grant_post):
        return grant_post.get_image_url() if grant_post else None

    def get_peer_reviews(self, instance):
        unified_document = instance.unified_document
        if not unified_document:
            return []

        serializer = DynamicReviewSerializer(
            unified_document.reviews.all(),
            many=True,
            _include_fields=[
                "id",
                "score",
                "is_assessed",
                "counts_in_score",
                "created_by",
                "created_date",
                "updated_date",
            ],
            context={
                "rev_drs_get_created_by": {
                    "_include_fields": [
                        "id",
                        "author_profile",
                        "first_name",
                        "last_name",
                    ]
                },
                "usr_dus_get_author_profile": {
                    "_include_fields": [
                        "id",
                        "first_name",
                        "last_name",
                        "profile_image",
                    ]
                },
            },
        )
        return serializer.data


class DynamicPostSerializer(
    DynamicModelFieldSerializer, ModeratedDocumentStatusSerializerMixin
):
    authors = SerializerMethodField()
    bounties = SerializerMethodField()
    created_by = SerializerMethodField()
    discussions = SerializerMethodField()
    discussion_aggregates = SerializerMethodField()
    peer_reviews = SerializerMethodField()
    purchases = SerializerMethodField()
    score = SerializerMethodField()
    unified_document = SerializerMethodField()
    unified_document_id = SerializerMethodField()
    user_vote = SerializerMethodField()
    image_url = SerializerMethodField()

    class Meta:
        model = ResearchhubPost
        exclude = ["note"]

    def to_representation(self, instance):
        """Redact private posts for viewers who are not allowed to see them.

        ``DynamicPostSerializer`` is the shared chokepoint through which post
        content is embedded in other resources (unified documents, comment
        threads, notifications, reviews, bounties, activity feeds). Guarding it
        here ensures a private preregistration's content never leaks via any of
        those paths to an unauthorized viewer.

        A listing can resolve visibility for a whole page in one query and pass
        the result as ``visible_post_ids`` in the context: the ids of the posts
        ``ResearchhubPost.visible_to`` admits for the request's viewer. Without
        it, each private post costs a visibility query.
        """
        unified_document = instance.unified_document
        if unified_document is not None and not (
            unified_document.is_public and unified_document.is_approved
        ):
            # A share token admits only the document it was issued for, so an
            # embedded neighbour in the same payload stays redacted.
            is_shared = (
                get_shared_unified_document_id(self.context.get("request"))
                == unified_document.id
            )
            if not is_shared and not self._is_visible(instance, unified_document):
                return {"id": instance.id, "is_public": False}
        return super().to_representation(instance)

    def _is_visible(self, post, unified_document):
        visible_post_ids = self.context.get("visible_post_ids")
        if visible_post_ids is not None:
            return post.id in visible_post_ids
        user = get_user_from_request(self.context)
        return unified_document.is_visible_to_user(user)

    def get_authors(self, post):
        context = self.context
        _context_fields = {
            "_include_fields": [
                "id",
                "first_name",
                "last_name",
                "user",
            ]
        }
        serializer = DynamicAuthorSerializer(
            post.ordered_authors, context=context, many=True, **_context_fields
        )
        return serializer.data

    def get_bounties(self, post):
        from reputation.serializers import DynamicBountySerializer

        context = self.context
        _context_fields = context.get("doc_dps_get_bounties", {})
        _select_related_fields = context.get("doc_dps_get_bounties_select", [])
        _prefetch_related_fields = context.get("doc_dps_get_bounties_prefetch", [])
        bounties = (
            post.unified_document.related_bounties.select_related(
                *_select_related_fields
            )
            .prefetch_related(*_prefetch_related_fields)
            .all()
        )
        serializer = DynamicBountySerializer(
            bounties,
            many=True,
            context=context,
            **_context_fields,
        )
        return serializer.data

    def get_discussions(self, post):
        from researchhub_comment.serializers import DynamicRhThreadSerializer

        context = self.context
        _context_fields = context.get("doc_dps_get_discussions", {})
        _select_related_fields = context.get("doc_dps_get_discussions_select", [])
        _prefetch_related_fields = context.get("doc_dps_get_discussions_prefetch", [])
        serializer = DynamicRhThreadSerializer(
            post.rh_threads.select_related(*_select_related_fields).prefetch_related(
                *_prefetch_related_fields
            ),
            many=True,
            context=context,
            **_context_fields,
        )
        return serializer.data

    def get_discussion_aggregates(self, post):
        return post.rh_threads.get_discussion_aggregates(post)

    def get_peer_reviews(self, post):
        from review.models import Review

        context = self.context
        _context_fields = context.get("doc_dps_get_peer_reviews", {})
        unified_document = post.unified_document
        if not unified_document:
            return []

        reviews = Review.objects.filter(
            unified_document=unified_document,
            is_removed=False,
        )
        serializer = DynamicReviewSerializer(
            reviews,
            many=True,
            context=context,
            **_context_fields,
        )
        return serializer.data

    def get_unified_document(self, post):
        from researchhub_document.serializers import DynamicUnifiedDocumentSerializer

        context = self.context
        _context_fields = context.get("doc_dps_get_unified_document", {})
        serializer = DynamicUnifiedDocumentSerializer(
            post.unified_document, context=context, **_context_fields
        )
        return serializer.data

    def get_unified_document_id(self, post):
        unified_document = post.unified_document
        return unified_document.id if unified_document is not None else None

    def get_created_by(self, post):
        context = self.context
        _context_fields = context.get("doc_dps_get_created_by", {})
        serializer = DynamicUserSerializer(
            post.created_by, context=context, **_context_fields
        )
        return serializer.data

    def get_purchases(self, post):
        from purchase.serializers import DynamicPurchaseSerializer

        context = self.context
        _context_fields = context.get("doc_dps_get_purchases", {})
        _select_related_fields = context.get("doc_dps_get_purchases_select", [])
        _prefetch_related_fields = context.get("doc_dps_get_purchases_prefetch", [])
        serializer = DynamicPurchaseSerializer(
            post.purchases.filter(purchase_type=Purchase.BOOST)
            .select_related(*_select_related_fields)
            .prefetch_related(*_prefetch_related_fields),
            many=True,
            context=context,
            **_context_fields,
        )
        return serializer.data

    def get_score(self, post):
        return post.unified_document.score

    def get_user_vote(self, post):
        vote = None
        user = get_user_from_request(self.context)
        _context_fields = self.context.get("doc_dps_get_user_vote", {})
        try:
            if user and not user.is_anonymous:
                vote = post.votes.get(created_by=user)
                vote = DynamicVoteSerializer(
                    vote,
                    context=self.context,
                    **_context_fields,
                ).data
            return vote
        except Vote.DoesNotExist:
            return None

    def get_image_url(self, post):
        return post.get_image_url()
