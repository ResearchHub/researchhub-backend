from django.contrib.auth.models import AnonymousUser
from django.test import TestCase
from rest_framework.test import APIRequestFactory

from ai_peer_review.models import (
    KeyInsightCheck,
    KeyInsightInactiveReason,
    KeyInsightItemState,
    KeyInsightItemType,
    KeyInsightVerdict,
    ProposalKeyInsight,
    ProposalKeyInsightItem,
    ProposalReview,
    RecheckStatus,
    Status,
)
from ai_peer_review.serializers import (
    ProposalKeyInsightSerializer,
    ProposalReviewSerializer,
)
from ai_peer_review.services.report_access import KeyInsightView, key_insight_view
from researchhub_comment.tests.helpers import create_rh_comment
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import (
    PREREGISTRATION,
)
from user.related_models.user_model import FOUNDATION_EMAIL
from user.tests.helpers import (
    create_hub_editor,
    create_random_authenticated_user,
    create_random_default_user,
)


class KeyInsightPayloadTests(TestCase):
    def setUp(self):
        self.author = create_random_authenticated_user("kip_author")
        self.coauthor = create_random_authenticated_user("kip_coauthor")
        self.editor, self.hub = create_hub_editor("kip_editor", "kip_hub")
        self.other_editor, _ = create_hub_editor("kip_other_editor", "kip_other_hub")
        self.moderator = create_random_authenticated_user("kip_mod", moderator=True)
        self.stranger = create_random_authenticated_user("kip_stranger")
        self.reviewer = create_random_authenticated_user("kip_reviewer")

        self.post = create_post(created_by=self.author, document_type=PREREGISTRATION)
        self.post.unified_document.hubs.add(self.hub)
        self.post.authors.add(self.coauthor.author_profile)

        self.review = ProposalReview.objects.create(
            unified_document=self.post.unified_document,
            status=Status.COMPLETED,
            result_data={"categories": {"overall_impact": {"score": 4}}},
        )
        self.key_insight = ProposalKeyInsight.objects.create(
            proposal_review=self.review,
            status=Status.COMPLETED,
            summary_first="First sentence.",
            summary_second="Second sentence.",
            facts=[{"label": "Runs", "value": "12 months"}],
            finished_by=self.editor,
            recheck_status=RecheckStatus.DONE,
        )
        self.clear = self._item("Clear point")
        self.marked = self._item(
            "Marked point",
            state=KeyInsightItemState.NEEDS_REVIEW,
            reviewer_question="Is the test named?",
            state_changed_by=self.editor,
        )
        self.in_review = self._item(
            "In review point",
            state=KeyInsightItemState.IN_REVIEW,
            reviewer_question="Is the sample size enough?",
        )
        self.resolved = self._item(
            "Resolved point",
            inactive_reason=KeyInsightInactiveReason.RESOLVED,
        )
        self.removed = self._item("Removed point", state=KeyInsightItemState.REMOVED)

        comment = create_rh_comment(post=self.post, created_by=self.reviewer)
        KeyInsightCheck.objects.create(
            item=self.in_review,
            comment=comment,
            user=self.reviewer,
            verdict=KeyInsightVerdict.AGREE,
            note="The full answer.",
            summary="Short summary.",
        )

    def _item(self, label, **fields):
        return ProposalKeyInsightItem.objects.create(
            key_insight=self.key_insight,
            item_type=KeyInsightItemType.WEAKNESS,
            label=label,
            **fields,
        )

    def _payload(self, user):
        request = APIRequestFactory().get("/")
        request.user = user
        return ProposalReviewSerializer(self.review, context={"request": request}).data

    @staticmethod
    def _labels(payload, key="items"):
        return [i["label"] for i in payload["key_insight"][key]]

    @staticmethod
    def _item_by_label(payload, label):
        return next(i for i in payload["key_insight"]["items"] if i["label"] == label)

    def test_new_fields_default_to_an_untouched_point(self):
        # Arrange
        item = ProposalKeyInsightItem.objects.create(
            key_insight=self.key_insight,
            item_type=KeyInsightItemType.STRENGTH,
            label="New",
        )

        # Act
        item.refresh_from_db()

        # Assert
        self.assertEqual(item.state, KeyInsightItemState.CLEAR)
        self.assertEqual(item.inactive_reason, "")
        self.assertTrue(item.is_active)
        self.assertEqual(item.ai_note, "")

    def test_public_view_hides_marks_inactive_removed_and_full_answers(self):
        # Arrange
        request = APIRequestFactory().get("/")
        request.user = AnonymousUser()

        # Act
        payload = ProposalReviewSerializer(
            self.review, context={"request": request}
        ).data

        # Assert
        self.assertEqual(
            self._labels(payload),
            ["Clear point", "Marked point", "In review point"],
        )
        self.assertEqual(payload["key_insight"]["inactive_items"], [])
        marked = self._item_by_label(payload, "Marked point")
        self.assertEqual(marked["state"], KeyInsightItemState.CLEAR)
        self.assertIsNone(marked["reviewer_question"])
        self.assertNotIn("state_changed_by_id", marked)
        in_review = self._item_by_label(payload, "In review point")
        self.assertEqual(in_review["reviewer_question"], "Is the sample size enough?")
        self.assertEqual(
            in_review["checks"],
            [
                {
                    "comment_id": in_review["checks"][0]["comment_id"],
                    "user": in_review["checks"][0]["user"],
                    "verdict": KeyInsightVerdict.AGREE,
                    "summary": "Short summary.",
                }
            ],
        )
        self.assertNotIn("finished_by_id", payload["key_insight"])

    def test_signed_in_stranger_gets_the_public_view(self):
        # Act
        payload = self._payload(self.stranger)

        # Assert
        self.assertEqual(
            self._labels(payload),
            ["Clear point", "Marked point", "In review point"],
        )
        self.assertEqual(
            self._item_by_label(payload, "Marked point")["state"],
            KeyInsightItemState.CLEAR,
        )

    def test_editor_of_the_proposals_hub_sees_everything(self):
        # Act
        payload = self._payload(self.editor)

        # Assert
        self.assertEqual(
            self._labels(payload),
            ["Clear point", "Marked point", "In review point"],
        )
        self.assertEqual(
            self._labels(payload, "inactive_items"),
            ["Resolved point", "Removed point"],
        )
        marked = self._item_by_label(payload, "Marked point")
        self.assertEqual(marked["state"], KeyInsightItemState.NEEDS_REVIEW)
        self.assertEqual(marked["reviewer_question"], "Is the test named?")
        self.assertEqual(marked["state_changed_by_id"], self.editor.id)
        check = self._item_by_label(payload, "In review point")["checks"][0]
        self.assertEqual(check["note"], "The full answer.")
        self.assertEqual(check["user_id"], self.reviewer.id)
        self.assertEqual(payload["key_insight"]["finished_by_id"], self.editor.id)

    def test_author_sees_inactive_but_not_removed_or_marks(self):
        # Act
        payload = self._payload(self.author)

        # Assert
        self.assertEqual(
            self._labels(payload),
            ["Clear point", "Marked point", "In review point"],
        )
        self.assertEqual(self._labels(payload, "inactive_items"), ["Resolved point"])
        resolved = payload["key_insight"]["inactive_items"][0]
        self.assertEqual(resolved["inactive_reason"], KeyInsightInactiveReason.RESOLVED)
        self.assertEqual(
            self._item_by_label(payload, "Marked point")["state"],
            KeyInsightItemState.CLEAR,
        )

    def test_credited_coauthor_gets_the_author_view(self):
        # Act
        view = key_insight_view(self.coauthor, self.review)

        # Assert
        self.assertEqual(view, KeyInsightView.AUTHOR)

    def test_any_hub_editor_gets_the_full_view_of_a_proposal_without_hubs(self):
        # Arrange: proposals are created without hubs
        self.post.unified_document.hubs.clear()

        # Act
        view = key_insight_view(self.other_editor, self.review)

        # Assert
        self.assertEqual(view, KeyInsightView.FULL)

    def test_regular_user_gets_the_public_view(self):
        # Act
        view = key_insight_view(self.stranger, self.review)

        # Assert
        self.assertEqual(view, KeyInsightView.PUBLIC)

    def test_moderator_and_foundation_get_the_full_view(self):
        # Arrange
        foundation = create_random_default_user("kip_foundation")
        foundation.email = FOUNDATION_EMAIL
        foundation.save(update_fields=["email"])

        # Act
        moderator_view = key_insight_view(self.moderator, self.review)
        foundation_view = key_insight_view(foundation, self.review)

        # Assert
        self.assertEqual(moderator_view, KeyInsightView.FULL)
        self.assertEqual(foundation_view, KeyInsightView.FULL)

    def test_key_insight_without_context_is_the_public_view(self):
        # Act
        data = ProposalKeyInsightSerializer(self.key_insight).data

        # Assert
        self.assertEqual(
            [i["label"] for i in data["items"]],
            ["Clear point", "Marked point", "In review point"],
        )
        self.assertEqual(data["summary_first"], "First sentence.")
        self.assertEqual(data["summary_second"], "Second sentence.")
        self.assertEqual(data["facts"], [{"label": "Runs", "value": "12 months"}])
        self.assertEqual(data["recheck_status"], RecheckStatus.DONE)

    def test_category_scores_only_for_a_completed_review(self):
        # Act
        payload = self._payload(self.stranger)
        self.review.status = Status.PROCESSING
        processing = self._payload(self.stranger)

        # Assert
        self.assertEqual(payload["category_scores"]["overall_impact"], 4)
        self.assertIsNone(processing["category_scores"])
        self.assertIsNone(payload["proposal_edited_since"])
