import logging

from rest_framework.serializers import ModelSerializer, SerializerMethodField

from hub.serializers import SimpleHubSerializer
from paper.serializers import DynamicPaperSerializer, PaperSerializer
from researchhub.serializers import DynamicModelFieldSerializer
from researchhub_document.models import ResearchhubUnifiedDocument
from researchhub_document.related_models.constants.document_type import (
    PAPER,
    RESEARCHHUB_POST_DOCUMENT_TYPES,
)
from researchhub_document.serializers import (
    DynamicPostSerializer,
    ResearchhubPostSerializer,
)
from user.serializers import DynamicUserSerializer, UserSerializer

logger = logging.getLogger(__name__)

# Set in the serializer context while a unified document's documents are being
# embedded, so a nested unified document can tell it is inside that payload.
EMBEDDING_DOCUMENTS_CONTEXT_KEY = "_doc_duds_embedding_documents"


class ResearchhubUnifiedDocumentSerializer(ModelSerializer):
    class Meta:
        model = ResearchhubUnifiedDocument
        fields = [
            "access_group",
            "created_by",
            "document_type",
            "documents",
            "hubs",
            "is_removed",
            "score",
        ]
        read_only_fields = [
            "access_group",
            "created_by",
            "document_type",
            "documents",
            "hubs",
            "id",
            "is_removed",
            "is_public",
            "published_date",
            "paper",
            "posts",
            "score",
        ]

    access_group = SerializerMethodField(method_name="get_access_group")
    created_by = SerializerMethodField(method_name="get_created_by")
    documents = SerializerMethodField(method_name="get_documents")
    hubs = SimpleHubSerializer(
        many=True, required=False, context={"no_subscriber_info": True}
    ).data

    def get_access_group(self, instance):
        # TODO: calvinhlee - access_group is for ELN. Work on this later
        return None

    def get_created_by(self, instance):
        return UserSerializer(instance.created_by, read_only=True).data

    def get_documents(self, instance):
        context = self.context
        doc_type = instance.document_type
        if doc_type in RESEARCHHUB_POST_DOCUMENT_TYPES:
            return ResearchhubPostSerializer(
                instance.posts, many=True, context=context
            ).data
        else:
            return PaperSerializer(instance.paper, context=context).data


class DynamicUnifiedDocumentSerializer(DynamicModelFieldSerializer):
    bounties = SerializerMethodField()
    documents = SerializerMethodField()
    document_filter = SerializerMethodField()
    created_by = SerializerMethodField()
    access_group = SerializerMethodField()
    hubs = SerializerMethodField()
    reviews = SerializerMethodField()
    fundraise = SerializerMethodField()
    grant = SerializerMethodField()
    recommendation_metadata = SerializerMethodField()

    class Meta:
        model = ResearchhubUnifiedDocument
        exclude = ["concepts"]

    def get_recommendation_metadata(self, unified_doc):
        if hasattr(unified_doc, "recommendation_metadata"):
            return unified_doc.recommendation_metadata

        return None

    def get_bounties(self, unified_doc):
        from reputation.serializers import DynamicBountySerializer

        context = self.context
        _context_fields = context.get("doc_duds_get_bounties", {})
        _filter_fields = _context_fields.get("_filter_fields", {})
        if unified_doc.related_bounties.exists():
            serializer = DynamicBountySerializer(
                unified_doc.related_bounties.filter(**_filter_fields),
                many=True,
                context=context,
                **_context_fields,
            )
            return serializer.data
        return []

    def get_documents(self, unified_doc):
        """Embed the document's posts or paper, one level deep.

        The embedded serializers share this context, and several of their
        fields lead back here: a post's own ``unified_document``, and the
        unified document of each of its reviews and bounties. With no context
        entry narrowing those fields the serializers call each other until the
        interpreter runs out of stack. So a call made while another one is
        embedding documents returns only their ids.
        """
        context = self.context
        is_nested = context.get(EMBEDDING_DOCUMENTS_CONTEXT_KEY, False)
        if is_nested:
            _context_fields = {"_include_fields": ["id"]}
        else:
            _context_fields = context.get("doc_duds_get_documents", {})
            context[EMBEDDING_DOCUMENTS_CONTEXT_KEY] = True
        doc_type = unified_doc.document_type
        try:
            if doc_type in RESEARCHHUB_POST_DOCUMENT_TYPES:
                return DynamicPostSerializer(
                    unified_doc.posts, many=True, context=context, **_context_fields
                ).data
            elif doc_type == PAPER:
                return DynamicPaperSerializer(
                    unified_doc.paper, context=context, **_context_fields
                ).data
            else:
                return None
        except Exception:
            logger.exception(
                "Failed to serialize documents for unified document %s", unified_doc.id
            )
            return None
        finally:
            if not is_nested:
                context.pop(EMBEDDING_DOCUMENTS_CONTEXT_KEY, None)

    def get_document_filter(self, unified_doc):
        from researchhub_document.serializers import DynamicDocumentFilterSerializer

        context = self.context
        _context_fields = context.get("doc_duds_get_document_filter", {})
        serializer = DynamicDocumentFilterSerializer(
            unified_doc.document_filter, context=context, **_context_fields
        )
        return serializer.data

    def get_created_by(self, unified_doc):
        context = self.context
        _context_fields = context.get("doc_duds_get_created_by", {})
        serializer = DynamicUserSerializer(
            unified_doc.created_by, context=context, **_context_fields
        )
        return serializer.data

    def get_access_group(self, unified_doc):
        # TODO: calvinhlee - access_group is for ELN. Work on this later
        return

    def get_hubs(self, unified_doc):
        context = self.context
        _context_fields = context.get("doc_duds_get_hubs", {})

        if _context_fields:
            include_fields = _context_fields.get("_include_fields", [])
            return list(unified_doc.hubs.values(*include_fields))

        return []

    def get_reviews(self, unified_doc):
        if not unified_doc.reviews.exists():
            return {"avg": 0.0, "count": 0}
        return unified_doc.get_review_details()

    def get_fundraise(self, unified_doc):
        if not unified_doc.fundraises.exists():
            return None

        fundraiser = unified_doc.fundraises.first()
        if not fundraiser:
            return None

        from purchase.serializers import DynamicFundraiseSerializer

        context = self.context
        _context_fields = context.get("doc_duds_get_fundraise", {})
        serializer = DynamicFundraiseSerializer(
            fundraiser, context=context, **_context_fields
        )
        return serializer.data

    def get_grant(self, unified_doc):
        from purchase.serializers import DynamicGrantSerializer

        context = self.context
        _context_fields = context.get("doc_duds_get_grant", {})
        _filter_fields = _context_fields.get("_filter_fields", {})

        grant = (
            unified_doc.grants.select_related("funding_pool")
            .filter(**_filter_fields)
            .first()
        )
        if grant:
            serializer = DynamicGrantSerializer(
                grant,
                context=context,
                **_context_fields,
            )
            return serializer.data
        return None
