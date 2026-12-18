from decimal import Decimal

from django.core.cache import cache
from rest_framework.test import APITestCase

from feed.models import FeaturedItem
from purchase.models import Fundraise, Grant
from purchase.related_models.constants.currency import USD
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
)
from user.tests.helpers import create_random_authenticated_user

URL = "/api/featured_items/"


class FeaturedItemTestMixin:
    def _create_rfp(self, title, organization="Org"):
        post = create_post(created_by=self.moderator, document_type=GRANT, title=title)
        Grant.objects.create(
            created_by=self.moderator,
            unified_document=post.unified_document,
            amount=Decimal("1000.00"),
            currency=USD,
            organization=organization,
            description="desc",
            status=Grant.OPEN,
        )
        return post

    def _create_proposal(self, title):
        post = create_post(
            created_by=self.moderator, document_type=PREREGISTRATION, title=title
        )
        Fundraise.objects.create(
            created_by=self.moderator,
            unified_document=post.unified_document,
            goal_amount=Decimal("5000.00"),
            goal_currency=USD,
            status=Fundraise.OPEN,
        )
        return post

    def _feature(self, item_type, post, position):
        return FeaturedItem.objects.create(
            item_type=item_type,
            unified_document=post.unified_document,
            position=position,
            added_by=self.moderator,
        )


class FeaturedItemViewTests(FeaturedItemTestMixin, APITestCase):
    def setUp(self):
        self.moderator = create_random_authenticated_user(
            "featured_view_mod", moderator=True
        )
        self.user = create_random_authenticated_user("featured_view_user")
        self.rfp_a = self._create_rfp("RFP A", organization="NSF")
        self.rfp_b = self._create_rfp("RFP B")

    def test_requires_moderator(self):
        # Arrange
        self.client.force_authenticate(self.user)
        body = {"type": "RFP", "unified_document_ids": [self.rfp_a.unified_document_id]}

        # Act
        responses = [
            self.client.get(URL, {"type": "RFP"}),
            self.client.put(f"{URL}replace/", body, format="json"),
        ]
        self.client.force_authenticate(None)
        responses.append(self.client.get(URL, {"type": "RFP"}))

        # Assert
        self.assertEqual(
            [response.status_code for response in responses], [403, 403, 401]
        )
        self.assertFalse(FeaturedItem.objects.exists())

    def test_list_returns_items_in_order_with_card_fields(self):
        # Arrange
        self._feature(FeaturedItem.RFP, self.rfp_b, 1)
        self._feature(FeaturedItem.RFP, self.rfp_a, 2)
        self.client.force_authenticate(self.moderator)

        # Act
        response = self.client.get(URL, {"type": "rfp"})

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["title"] for row in response.data], ["RFP B", "RFP A"])
        self.assertEqual(response.data[1]["organization"], "NSF")
        self.assertEqual(response.data[1]["post_id"], self.rfp_a.id)
        self.assertEqual(response.data[1]["type"], "RFP")
        self.assertIn("image_url", response.data[1])
        self.assertIn("slug", response.data[1])

    def test_list_refuses_unknown_type(self):
        # Arrange
        self.client.force_authenticate(self.moderator)

        # Act
        response = self.client.get(URL, {"type": "PAPER"})

        # Assert
        self.assertEqual(response.status_code, 400)

    def test_replace_saves_adds_removes_and_order_at_once(self):
        # Arrange
        self._feature(FeaturedItem.RFP, self.rfp_a, 1)
        rfp_c = self._create_rfp("RFP C")
        self.client.force_authenticate(self.moderator)

        # Act
        response = self.client.put(
            f"{URL}replace/",
            {
                "type": "RFP",
                "unified_document_ids": [
                    rfp_c.unified_document_id,
                    self.rfp_b.unified_document_id,
                ],
            },
            format="json",
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["title"] for row in response.data], ["RFP C", "RFP B"])
        self.assertEqual([row["position"] for row in response.data], [1, 2])
        self.assertFalse(
            FeaturedItem.objects.filter(
                unified_document=self.rfp_a.unified_document
            ).exists()
        )

    def test_replace_with_empty_list_clears_it(self):
        # Arrange
        self._feature(FeaturedItem.RFP, self.rfp_a, 1)
        self.client.force_authenticate(self.moderator)

        # Act
        response = self.client.put(
            f"{URL}replace/", {"type": "RFP", "unified_document_ids": []}, format="json"
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])
        self.assertFalse(FeaturedItem.objects.exists())

    def test_replace_refuses_wrong_kind_duplicates_and_bad_type(self):
        # Arrange
        proposal = self._create_proposal("Proposal")
        self._feature(FeaturedItem.RFP, self.rfp_a, 1)
        self.client.force_authenticate(self.moderator)
        rfp_id = self.rfp_b.unified_document_id

        # Act
        wrong_kind = self.client.put(
            f"{URL}replace/",
            {
                "type": "RFP",
                "unified_document_ids": [rfp_id, proposal.unified_document_id],
            },
            format="json",
        )
        duplicate = self.client.put(
            f"{URL}replace/",
            {"type": "RFP", "unified_document_ids": [rfp_id, rfp_id]},
            format="json",
        )
        bad_type = self.client.put(
            f"{URL}replace/",
            {"type": "PAPER", "unified_document_ids": [rfp_id]},
            format="json",
        )

        # Assert
        self.assertEqual(wrong_kind.status_code, 400)
        self.assertIn("Only open RFPs", wrong_kind.data["detail"])
        self.assertEqual(duplicate.status_code, 400)
        self.assertEqual(bad_type.status_code, 400)
        self.assertEqual(
            list(FeaturedItem.objects.values_list("unified_document_id", flat=True)),
            [self.rfp_a.unified_document_id],
        )


class FeaturedOrderingFeedTests(FeaturedItemTestMixin, APITestCase):
    def setUp(self):
        cache.clear()
        self.moderator = create_random_authenticated_user(
            "featured_feed_mod", moderator=True
        )
        self.rfps = [self._create_rfp(f"RFP {i}") for i in range(3)]
        self.proposals = [self._create_proposal(f"Proposal {i}") for i in range(3)]

    def tearDown(self):
        cache.clear()

    @staticmethod
    def _ids(response):
        return [row["content_object"]["id"] for row in response.data["results"]]

    def test_grant_feed_featured_returns_only_featured_in_order(self):
        # Arrange
        self._feature(FeaturedItem.RFP, self.rfps[2], 1)
        self._feature(FeaturedItem.RFP, self.rfps[0], 5)
        self._feature(FeaturedItem.PROPOSAL, self.rfps[1], 1)  # other type: ignored

        # Act
        response = self.client.get(
            "/api/grant_feed/", {"ordering": "featured", "status": "OPEN"}
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._ids(response), [self.rfps[2].id, self.rfps[0].id])

    def test_funding_feed_featured_returns_only_featured_in_order(self):
        # Arrange
        self._feature(FeaturedItem.PROPOSAL, self.proposals[1], 1)
        self._feature(FeaturedItem.PROPOSAL, self.proposals[0], 2)

        # Act
        response = self.client.get(
            "/api/funding_feed/", {"ordering": "featured", "fundraise_status": "OPEN"}
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self._ids(response), [self.proposals[1].id, self.proposals[0].id]
        )

    def test_featured_with_nothing_featured_is_empty(self):
        # Act
        grants = self.client.get("/api/grant_feed/", {"ordering": "featured"})
        proposals = self.client.get("/api/funding_feed/", {"ordering": "featured"})

        # Assert
        self.assertEqual(grants.data["results"], [])
        self.assertEqual(proposals.data["results"], [])

    def test_default_orderings_are_unchanged(self):
        # Arrange
        self._feature(FeaturedItem.RFP, self.rfps[0], 1)

        # Act
        response = self.client.get("/api/grant_feed/")

        # Assert
        self.assertEqual(len(response.data["results"]), 3)
