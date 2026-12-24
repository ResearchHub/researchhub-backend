from django.db.models import Sum
from rest_framework.serializers import SerializerMethodField

from discussion.models import Vote
from discussion.serializers import (
    GenericReactionSerializer,
    GenericReactionSerializerMixin,
    VoteSerializer,
)
from purchase.serializers import DynamicPurchaseSerializer
from researchhub.serializers import DynamicModelFieldSerializer
from researchhub_comment.models import RhCommentModel
from researchhub_comment.serializers.constants.rh_comment_serializer_contants import (
    RH_COMMENT_FIELDS,
    RH_COMMENT_READ_ONLY_FIELDS,
)
from researchhub_document.services.rich_text_sanitizer_service import (
    sanitize_editor_document,
)
from review.serializers.review_serializer import DynamicReviewSerializer
from user.serializers import DynamicUserSerializer
from utils.http import get_user_from_request

# Replies nest this many levels under a serialized comment, matching the web
# thread; deeper replies load on request through that reply's detail endpoint.
MAX_REPLY_DEPTH = 5


class SanitizedCommentContentMixin:
    def to_representation(self, instance):
        data = super().to_representation(instance)
        if "comment_content_json" in data:
            data["comment_content_json"] = sanitize_editor_document(
                data["comment_content_json"]
            )
        return data


class RhCommentSerializer(SanitizedCommentContentMixin, GenericReactionSerializer):
    class Meta:
        model = RhCommentModel
        fields = [
            *GenericReactionSerializerMixin.EXPOSABLE_FIELDS,
            *RH_COMMENT_FIELDS,
        ]
        read_only_fields = [
            *GenericReactionSerializerMixin.READ_ONLY_FIELDS,
            *RH_COMMENT_READ_ONLY_FIELDS,
        ]

    children_count = SerializerMethodField()
    children = SerializerMethodField()

    def validate_comment_content_json(self, value):
        return sanitize_editor_document(value)

    def get_children_count(self, comment):
        return comment.children_count

    def get_children(self, rh_comment):
        return RhCommentSerializer(
            instance=rh_comment.children,
            many=True,
        ).data


class DynamicRhCommentSerializer(
    SanitizedCommentContentMixin,
    GenericReactionSerializer,
    GenericReactionSerializerMixin,
    DynamicModelFieldSerializer,
):
    awarded_bounty_amount = SerializerMethodField()
    bounty_creator_id = SerializerMethodField()
    created_by = SerializerMethodField()
    thread = SerializerMethodField()
    children_count = SerializerMethodField()
    children = SerializerMethodField()
    hidden_replies_count = SerializerMethodField()
    purchases = SerializerMethodField()
    bounties = SerializerMethodField()
    user_vote = SerializerMethodField()
    review = SerializerMethodField()
    parent = SerializerMethodField()

    class Meta:
        fields = "__all__"
        model = RhCommentModel

    def get_parent(self, comment):
        context = self.context
        _context_fields = context.get(
            "rhc_dcs_get_parent", {"_include_fields": ("id",)}
        )

        if not comment.parent:
            return None

        serializer = DynamicRhCommentSerializer(
            comment.parent, context=context, **_context_fields
        )
        return serializer.data

    def get_created_by(self, comment):
        context = self.context
        _context_fields = context.get("rhc_dcs_get_created_by", {})
        serializer = DynamicUserSerializer(
            comment.created_by, context=context, **_context_fields
        )
        return serializer.data

    def get_thread(self, comment):
        from researchhub_comment.serializers import DynamicRhThreadSerializer
        from researchhub_comment.serializers.utils import (
            create_thread_reference,
            increment_depth,
            should_use_reference_only,
        )

        context = self.context
        _context_fields = context.get("rhc_dcs_get_thread", {})

        # Use depth limiting to prevent circular dependencies
        if should_use_reference_only(context):
            return create_thread_reference(comment.thread)

        # Full serialization for shallow depths
        new_context = increment_depth(context)
        serializer = DynamicRhThreadSerializer(
            comment.thread, context=new_context, **_context_fields
        )
        return serializer.data

    def get_children_count(self, comment):
        return comment.children_count

    def _get_reply_depth(self) -> int:
        """Returns how many levels below the serialized root this comment sits."""
        return self.context.get("rhc_dcs_get_children_depth", 0)

    def get_hidden_replies_count(self, comment: RhCommentModel) -> int:
        """Counts the replies, at every level, that the depth cap leaves out."""
        if self._get_reply_depth() < MAX_REPLY_DEPTH:
            return 0
        return comment.get_total_children_count()

    def get_children(self, comment):
        context = self.context
        # If the view key does not exist, ensure VIEWSET.get_serializer_context()
        # is called to properly to create the serializer context
        view = context.get("view", None)
        _context_fields = context.get("rhc_dcs_get_children", {})
        _filter_fields = _context_fields.get("_filter_fields", {})
        _select_related_fields = _context_fields.get("_select_related_fields", [])
        _prefetch_related_fields = _context_fields.get("_prefetch_related_fields", [])
        depth = self._get_reply_depth()
        # A reply listed as its own page entry would repeat its subtree, which
        # every ancestor on the page already nests.
        is_listed_reply = (
            depth == 0
            and comment.parent_id is not None
            and getattr(view, "action", None) == "list"
        )

        if depth >= MAX_REPLY_DEPTH or is_listed_reply:
            return []

        if view:
            qs = view.filter_queryset(comment.children)
        else:
            qs = comment.children.filter(**_filter_fields)

        serializer = DynamicRhCommentSerializer(
            qs.select_related(*_select_related_fields).prefetch_related(
                *_prefetch_related_fields
            ),
            many=True,
            context={**context, "rhc_dcs_get_children_depth": depth + 1},
            **_context_fields,
        )
        return serializer.data

    def get_purchases(self, comment):
        context = self.context
        _context_fields = context.get("rhc_dcs_get_purchases", {})
        serializer = DynamicPurchaseSerializer(
            comment.purchases, many=True, context=context, **_context_fields
        )
        return serializer.data

    def get_bounties(self, comment):
        from reputation.serializers import DynamicBountySerializer

        context = self.context
        _context_fields = context.get("rhc_dcs_get_bounties", {})
        serializer = DynamicBountySerializer(
            comment.bounties.all(), many=True, context=context, **_context_fields
        )
        return serializer.data

    def get_awarded_bounty_amount(self, comment):
        amount_awarded = None
        bounty_solution = comment.bounty_solution

        if not bounty_solution.exists():
            return None

        if bounty_solution := bounty_solution.first():
            bounty = bounty_solution.bounty
            escrow = bounty.escrow
            comment_creator = comment.created_by
            amount_awarded = (
                comment_creator.escrowrecipients_set.filter(escrow=escrow)
                .aggregate(Sum("amount"))
                .get("amount__sum", None)
            )

        return amount_awarded

    def get_bounty_creator_id(self, comment):
        bounty_solution = comment.bounty_solution

        if not bounty_solution.exists():
            return None

        if bounty_solution := bounty_solution.first():
            return bounty_solution.bounty.created_by_id

        return None

    def get_user_vote(self, comment):
        vote = None
        user = get_user_from_request(self.context)
        try:
            if user and not user.is_anonymous:
                vote = comment.votes.get(created_by=user)
                vote = VoteSerializer(vote).data
            return vote
        except Vote.DoesNotExist:
            return None

        return None

    def get_review(self, comment):
        context = self.context
        _context_fields = context.get("rhc_dcs_get_review", {})
        reviews = comment.reviews
        if reviews.exists():
            review = reviews.first()
            serializer = DynamicReviewSerializer(
                review, many=False, context=context, **_context_fields
            )
            return serializer.data
