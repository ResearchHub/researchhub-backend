import time
from decimal import Decimal

from django.test import override_settings
from rest_framework import status
from rest_framework.test import APITestCase

from ai_peer_review.models import (
    KeyInsightItemState,
    KeyInsightItemType,
    ProposalKeyInsight,
    ProposalKeyInsightItem,
    ProposalReview,
    Status,
)
from purchase.models import Grant, GrantApplication
from reputation.distributions import Distribution as Dist
from reputation.distributor import Distributor
from reputation.models import Bounty, BountyFee
from researchhub_comment.models import RhCommentModel
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
)
from user.related_models.user_model import FOUNDATION_EMAIL
from user.tests.helpers import create_random_authenticated_user, create_user

ON = override_settings(AI_REVIEW_EDITOR_FLOW="on")


class ReviewBountyPointsTests(APITestCase):
    def setUp(self):
        create_user(email="bank@researchhub.com")
        self.foundation = create_user(email=FOUNDATION_EMAIL)
        self.stranger = create_random_authenticated_user("rbp_stranger")
        BountyFee.objects.create(rh_pct=0.07, dao_pct=0.02)
        Distributor(
            Dist("REWARD", 1_000_000, give_rep=False),
            self.foundation,
            self.foundation,
            time.time(),
            self.foundation,
        ).distribute()

        author = create_random_authenticated_user("rbp_author")
        grant_post = create_post(created_by=self.foundation, document_type=GRANT)
        grant = Grant.objects.create(
            created_by=self.foundation,
            unified_document=grant_post.unified_document,
            amount=Decimal(10000),
            description="RFP",
            status=Grant.OPEN,
        )
        self.post = create_post(
            created_by=author, document_type=PREREGISTRATION, title="Proposal"
        )
        GrantApplication.objects.create(
            grant=grant, preregistration_post=self.post, applicant=author
        )
        self.review = ProposalReview.objects.create(
            unified_document=self.post.unified_document,
            grant=grant,
            status=Status.COMPLETED,
        )
        self.key_insight = ProposalKeyInsight.objects.create(
            proposal_review=self.review, status=Status.COMPLETED
        )
        self.marked = self._item("Marked", state=KeyInsightItemState.NEEDS_REVIEW)
        self.clear = self._item("Clear")

    def _item(self, label, **fields):
        return ProposalKeyInsightItem.objects.create(
            key_insight=self.key_insight,
            item_type=KeyInsightItemType.WEAKNESS,
            label=label,
            **fields,
        )

    def _open_bounty(self, **extra):
        self.client.force_authenticate(self.foundation)
        return self.client.post(
            f"/api/researchhubpost/{self.post.id}/comments/create_comment_with_bounty/",
            {
                "comment_content_json": {"ops": [{"insert": "Please check."}]},
                "amount": 100,
                "bounty_type": Bounty.Type.REVIEW,
                **extra,
            },
            format="json",
        )

    def _add_points(self, user, body):
        self.client.force_authenticate(user)
        return self.client.post(
            f"/api/ai_peer_review/proposal-review/{self.review.id}/bounty-points/",
            body,
            format="json",
        )

    def _bounty(self):
        return Bounty.objects.get(unified_document=self.post.unified_document)

    def test_without_points_a_bounty_is_created_as_before(self):
        # Act
        response = self._open_bounty()

        # Assert
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(self._bounty().status, Bounty.OPEN)

    def test_points_are_refused_while_the_setting_is_off(self):
        # Act
        response = self._open_bounty(key_insight_item_ids=[self.marked.id])

        # Assert
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Bounty.objects.exists())
        self.assertFalse(RhCommentModel.objects.exists())

    @ON
    def test_bounty_with_points_puts_them_in_review_with_edited_questions(self):
        # Act
        response = self._open_bounty(
            key_insight_item_ids=[self.marked.id, self.clear.id],
            key_insight_questions={str(self.clear.id): " Is n justified? "},
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        bounty = self._bounty()
        for item in (self.marked, self.clear):
            item.refresh_from_db()
            self.assertEqual(item.state, KeyInsightItemState.IN_REVIEW)
            self.assertEqual(item.bounty, bounty)
            self.assertEqual(item.state_changed_by, self.foundation)
        self.assertEqual(self.clear.reviewer_question, "Is n justified?")

    @ON
    def test_points_go_only_on_a_review_bounty(self):
        # Act
        response = self._open_bounty(
            bounty_type=Bounty.Type.ANSWER, key_insight_item_ids=[self.marked.id]
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(Bounty.objects.exists())

    @ON
    def test_bad_point_creates_nothing(self):
        # Arrange
        removed = self._item("Removed", state=KeyInsightItemState.REMOVED)

        # Act
        bad_state = self._open_bounty(key_insight_item_ids=[removed.id])
        unknown = self._open_bounty(key_insight_item_ids=[999999])

        # Assert
        self.assertEqual(bad_state.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(unknown.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(Bounty.objects.exists())
        self.assertFalse(RhCommentModel.objects.exists())

    @ON
    def test_second_review_bounty_with_points_is_refused(self):
        # Arrange
        self._open_bounty(key_insight_item_ids=[self.marked.id])

        # Act
        response = self._open_bounty(key_insight_item_ids=[self.clear.id])

        # Assert
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Bounty.objects.count(), 1)

    def test_points_cannot_be_added_to_an_open_bounty(self):
        # Act
        response = self._add_points(
            self.foundation, {"key_insight_item_ids": [self.clear.id]}
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @ON
    def test_tiptap_bounty_text_lists_the_points_and_questions(self):
        # Act
        response = self._open_bounty(
            comment_content_type="TIPTAP",
            comment_content_json={"type": "doc", "content": []},
            key_insight_item_ids=[self.marked.id, self.clear.id],
            key_insight_questions={str(self.clear.id): "Is n justified?"},
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        nodes = RhCommentModel.objects.get().comment_content_json["content"]
        self.assertEqual(
            nodes[0]["content"][0]["text"], "Reviewers are asked to check these points:"
        )
        items = [i["content"][0]["content"] for i in nodes[1]["content"]]
        self.assertEqual(nodes[1]["type"], "bulletList")
        self.assertEqual([i[0]["text"] for i in items], ["Marked", "Clear"])
        self.assertEqual(items[1][1]["text"], ": Is n justified?")

    @ON
    def test_quill_bounty_text_keeps_its_words_and_lists_the_points(self):
        # Arrange
        self.marked.reviewer_question = "Is the test named?"
        self.marked.save()

        # Act
        response = self._open_bounty(
            comment_content_type="QUILL_EDITOR",
            key_insight_item_ids=[self.marked.id],
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        ops = RhCommentModel.objects.get().comment_content_json["ops"]
        text = "".join(op["insert"] for op in ops)
        self.assertTrue(text.startswith("Please check."))
        self.assertIn("Marked: Is the test named?", text)
        self.assertEqual(ops[-1], {"insert": "\n", "attributes": {"list": "bullet"}})

    @ON
    def test_bounty_text_without_a_content_type_is_treated_as_quill(self):
        # Act
        response = self._open_bounty(key_insight_item_ids=[self.marked.id])

        # Assert
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        ops = RhCommentModel.objects.get().comment_content_json["ops"]
        text = "".join(op["insert"] for op in ops)
        self.assertTrue(text.startswith("Please check."))
        self.assertIn("Reviewers are asked to check these points:", text)
        self.assertIn("Marked", text)

    def test_bounty_without_points_keeps_its_text(self):
        # Act
        self._open_bounty(comment_content_type="QUILL_EDITOR")

        # Assert
        self.assertEqual(
            RhCommentModel.objects.get().comment_content_json,
            {"ops": [{"insert": "Please check."}]},
        )

    @ON
    def test_cancelled_bounty_gives_its_points_back(self):
        # Arrange
        self._open_bounty(key_insight_item_ids=[self.marked.id])
        bounty = self._bounty()

        # Act
        response = self.client.post(f"/api/bounty/{bounty.id}/cancel_bounty/")

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.marked.refresh_from_db()
        self.assertEqual(self.marked.state, KeyInsightItemState.NEEDS_REVIEW)
        self.assertIsNone(self.marked.bounty)

    @ON
    def test_expired_bounty_gives_its_points_back(self):
        # Arrange
        self._open_bounty(key_insight_item_ids=[self.clear.id])

        # Act
        self._bounty().close(Bounty.EXPIRED)

        # Assert
        self.clear.refresh_from_db()
        self.assertEqual(self.clear.state, KeyInsightItemState.NEEDS_REVIEW)
        self.assertIsNone(self.clear.bounty)
