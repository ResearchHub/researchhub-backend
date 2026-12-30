from collections.abc import Iterator

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory

from reputation.models import Bounty, BountySolution, Escrow
from reputation.serializers import DynamicBountySerializer, DynamicEscrowSerializer
from reputation.serializers.bounty_serializer import SERIALIZING_BOUNTY_CONTEXT_KEY
from researchhub_comment.serializers import DynamicRhCommentSerializer
from researchhub_comment.tests.helpers import create_rh_comment
from researchhub_document.helpers import create_post
from researchhub_document.serializers import DynamicPostSerializer
from user.tests.helpers import create_random_default_user

# The unbounded cycle ran for thousands of levels. A post with one bounty on
# its unified document measures 448 queries; the ceiling leaves room for fields
# added later without letting another level through.
MAX_QUERIES = 600


def _embedded_bounties(payload: object, depth: int = 1) -> Iterator[tuple[int, list]]:
    """Yield every ``bounties`` list in a payload with its nesting depth."""
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key == "bounties" and isinstance(value, list):
                yield depth, value
                yield from _embedded_bounties(value, depth + 1)
            else:
                yield from _embedded_bounties(value, depth)
    elif isinstance(payload, list):
        for item in payload:
            yield from _embedded_bounties(item, depth)


def _create_bounty(created_by, item, unified_document, parent=None):
    content_type = ContentType.objects.get_for_model(item)
    escrow = Escrow.objects.create(
        created_by=created_by,
        hold_type=Escrow.BOUNTY,
        amount_holding=100,
        object_id=item.id,
        content_type=content_type,
    )
    return Bounty.objects.create(
        amount=100,
        created_by=created_by,
        item_content_type=content_type,
        item_object_id=item.id,
        escrow=escrow,
        unified_document=unified_document,
        parent=parent,
    )


class BountyOnUnifiedDocumentCycleTests(TestCase):
    """A bounty placed on a unified document is embedded one level deep."""

    def setUp(self):
        self.author = create_random_default_user("bounty_cycle_author")
        self.post = create_post(created_by=self.author)
        self.unified_document = self.post.unified_document
        # The bounty's unified document, item and escrow item are all the
        # post's unified document, so each of those fields leads back to it.
        self.bounty = _create_bounty(
            self.author, self.unified_document, self.unified_document
        )
        self.request = APIRequestFactory().get("/")
        self.request.user = self.author

    def test_post_without_field_context_embeds_each_bounty_once(self):
        # Arrange
        context = {"request": self.request}

        # Act
        with CaptureQueriesContext(connection) as queries:
            data = DynamicPostSerializer(self.post, context=context).data

        # Assert
        self.assertLess(len(queries), MAX_QUERIES)
        self.assertEqual(data["bounties"][0]["amount"], "100.0000000000")
        embedded = list(_embedded_bounties(data))
        self.assertEqual({depth for depth, _ in embedded}, {1, 2})
        for depth, bounties in embedded:
            if depth == 1:
                self.assertEqual(bounties[0]["created_by"]["id"], self.author.id)
            else:
                self.assertEqual(bounties, [{"id": self.bounty.id}])

    def test_bounty_unified_document_and_item_list_the_bounty_by_id(self):
        # Act
        data = DynamicBountySerializer(
            self.bounty, context={"request": self.request}
        ).data

        # Assert
        self.assertEqual(data["unified_document"]["id"], self.unified_document.id)
        self.assertEqual(data["unified_document"]["bounties"], [{"id": self.bounty.id}])
        self.assertEqual(data["item"]["bounties"], [{"id": self.bounty.id}])
        self.assertEqual(data["escrow"]["item"]["bounties"], [{"id": self.bounty.id}])

    def test_escrow_without_field_context_embeds_each_bounty_once(self):
        # Act
        data = DynamicEscrowSerializer(
            self.bounty.escrow, context={"request": self.request}
        ).data

        # Assert
        bounty = data["item"]["bounties"][0]
        self.assertEqual(bounty["created_by"]["id"], self.author.id)
        self.assertEqual(
            bounty["unified_document"]["bounties"], [{"id": self.bounty.id}]
        )

    def test_context_is_left_as_given_so_it_can_be_reused(self):
        # Arrange
        context = {"request": self.request}
        other_post = create_post(title="Another post", created_by=self.author)
        other_bounty = _create_bounty(
            self.author, other_post.unified_document, other_post.unified_document
        )

        # Act
        _ = DynamicPostSerializer(self.post, context=context).data
        data = DynamicBountySerializer(
            [self.bounty, other_bounty],
            many=True,
            _include_fields=["id", "amount", "status"],
            context=context,
        ).data

        # Assert
        self.assertNotIn(SERIALIZING_BOUNTY_CONTEXT_KEY, context)
        self.assertEqual(
            [dict(bounty) for bounty in data],
            [
                {"id": self.bounty.id, "amount": "100.0000000000", "status": "OPEN"},
                {"id": other_bounty.id, "amount": "100.0000000000", "status": "OPEN"},
            ],
        )


class BountyOnCommentCycleTests(TestCase):
    """A bounty placed on a comment is embedded one level deep."""

    def setUp(self):
        self.author = create_random_default_user("bounty_cycle_author")
        self.contributor = create_random_default_user("bounty_cycle_contributor")
        self.post = create_post(created_by=self.author)
        self.comment = create_rh_comment(post=self.post, created_by=self.author)
        self.answer = create_rh_comment(post=self.post, created_by=self.contributor)
        self.bounty = _create_bounty(
            self.author, self.comment, self.post.unified_document
        )
        # A contribution to an open bounty is a child bounty on the same item.
        self.contribution = _create_bounty(
            self.contributor,
            self.comment,
            self.post.unified_document,
            parent=self.bounty,
        )
        BountySolution.objects.create(
            bounty=self.bounty,
            created_by=self.contributor,
            content_type=ContentType.objects.get_for_model(self.answer),
            object_id=self.answer.id,
        )
        self.request = APIRequestFactory().get("/")
        self.request.user = self.author

    def test_comment_without_field_context_embeds_each_bounty_once(self):
        # Act
        data = DynamicRhCommentSerializer(
            self.comment, context={"request": self.request}
        ).data

        # Assert
        bounties = {bounty["id"]: bounty for bounty in data["bounties"]}
        bounty = bounties[self.bounty.id]
        self.assertEqual(bounty["created_by"]["id"], self.author.id)
        self.assertCountEqual(
            bounty["item"]["bounties"],
            [{"id": self.bounty.id}, {"id": self.contribution.id}],
        )
        self.assertEqual(bounty["solutions"][0]["bounty"], {"id": self.bounty.id})
        self.assertEqual(
            bounties[self.contribution.id]["parent"], {"id": self.bounty.id}
        )

    def test_parent_pinned_to_its_id_is_unchanged(self):
        # Arrange
        context = {
            "request": self.request,
            "rep_dbs_get_parent": {"_include_fields": ("id",)},
        }

        # Act
        data = DynamicBountySerializer(
            self.contribution,
            _include_fields=("id", "parent", "status"),
            context=context,
        ).data

        # Assert
        self.assertEqual(
            dict(data),
            {
                "id": self.contribution.id,
                "parent": {"id": self.bounty.id},
                "status": "OPEN",
            },
        )
