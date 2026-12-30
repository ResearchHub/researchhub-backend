from collections.abc import Iterator

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory

from researchhub_document.helpers import create_post
from researchhub_document.models import ResearchhubPost
from researchhub_document.serializers import (
    DynamicPostSerializer,
    DynamicUnifiedDocumentSerializer,
)
from researchhub_document.serializers.researchhub_unified_document_serializer import (
    EMBEDDING_DOCUMENTS_CONTEXT_KEY,
)
from review.models import Review
from review.serializers.review_serializer import DynamicReviewSerializer
from user.tests.helpers import create_random_default_user

# The unbounded cycle ran about 23 queries per level for thousands of levels.
# Two levels with one review measure 140; the ceiling leaves room for fields
# added later without letting another level through.
MAX_QUERIES = 200


def _embedded_documents(payload: object, depth: int = 1) -> Iterator[tuple[int, list]]:
    """Yield every ``documents`` list in a payload with its nesting depth."""
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key == "documents" and isinstance(value, list):
                yield depth, value
                yield from _embedded_documents(value, depth + 1)
            else:
                yield from _embedded_documents(value, depth)
    elif isinstance(payload, list):
        for item in payload:
            yield from _embedded_documents(item, depth)


class PostUnifiedDocumentCycleTests(TestCase):
    """Posts and unified documents embed each other one level deep at most."""

    def setUp(self):
        self.author = create_random_default_user("cycle_author")
        self.reviewer = create_random_default_user("cycle_reviewer")
        self.post = create_post(created_by=self.author)
        self.unified_document = self.post.unified_document
        # A review leads back to the unified document without going through
        # the post's own `unified_document` field.
        self.review = Review.objects.create(
            created_by=self.reviewer,
            unified_document=self.unified_document,
            content_type=ContentType.objects.get_for_model(ResearchhubPost),
            object_id=self.post.id,
            score=8,
        )
        self.request = APIRequestFactory().get("/")
        self.request.user = self.author

    def test_post_without_field_context_stops_after_one_embedded_post(self):
        # Arrange
        context = {"request": self.request}

        # Act
        with CaptureQueriesContext(connection) as queries:
            data = DynamicPostSerializer(self.post, context=context).data

        # Assert
        self.assertLess(len(queries), MAX_QUERIES)
        embedded = list(_embedded_documents(data))
        self.assertEqual({depth for depth, _ in embedded}, {1, 2})
        for depth, documents in embedded:
            if depth == 1:
                self.assertEqual(documents[0]["title"], self.post.title)
            else:
                self.assertEqual(documents, [{"id": self.post.id}])

    def test_post_reached_through_its_review_stops_after_one_embedded_post(self):
        # Act
        data = DynamicPostSerializer(self.post, context={"request": self.request}).data

        # Assert
        embedded_post = data["peer_reviews"][0]["unified_document"]["documents"][0]
        self.assertEqual(embedded_post["title"], self.post.title)
        self.assertEqual(
            embedded_post["peer_reviews"][0]["unified_document"]["documents"],
            [{"id": self.post.id}],
        )

    def test_unified_document_embeds_whole_posts_at_the_first_level(self):
        # Arrange
        context = {
            "request": self.request,
            "doc_duds_get_documents": {"_include_fields": ["id", "title", "slug"]},
        }

        # Act
        data = DynamicUnifiedDocumentSerializer(
            self.unified_document,
            _include_fields=["id", "documents"],
            context=context,
        ).data

        # Assert
        self.assertEqual(
            data["documents"],
            [{"id": self.post.id, "title": self.post.title, "slug": self.post.slug}],
        )

    def test_context_is_left_as_given_so_it_can_be_reused(self):
        # Arrange
        context = {"request": self.request}
        other_post = create_post(title="Another post", created_by=self.author)

        # Act
        _ = DynamicPostSerializer(self.post, context=context).data
        data = DynamicUnifiedDocumentSerializer(
            other_post.unified_document, context=context
        ).data

        # Assert
        self.assertNotIn(EMBEDDING_DOCUMENTS_CONTEXT_KEY, context)
        self.assertEqual(data["documents"][0]["title"], "Another post")

    def test_review_unified_document_fields_come_from_their_own_context_entry(self):
        # Arrange
        context = {
            "request": self.request,
            "rev_drs_get_created_by": {"_include_fields": ["id", "first_name"]},
            "rev_drs_get_unified_document": {
                "_include_fields": ["id", "document_type"]
            },
        }

        # Act
        data = DynamicReviewSerializer(
            self.review,
            _include_fields=["id", "created_by", "unified_document"],
            context=context,
        ).data

        # Assert
        self.assertEqual(
            data["unified_document"],
            {
                "id": self.unified_document.id,
                "document_type": self.unified_document.document_type,
            },
        )
        self.assertEqual(
            data["created_by"],
            {"id": self.reviewer.id, "first_name": self.reviewer.first_name},
        )
