import json
import time
from decimal import Decimal
from unittest import TestCase as PlainTestCase
from unittest.mock import MagicMock, patch

from django.contrib.contenttypes.models import ContentType
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from ai_peer_review import tasks
from ai_peer_review.models import (
    KeyInsightCheck,
    KeyInsightItemState,
    KeyInsightItemType,
    KeyInsightVerdict,
    ProposalKeyInsight,
    ProposalKeyInsightItem,
    ProposalReview,
    Status,
)
from ai_peer_review.services.key_insight_answers import parse_answers
from ai_peer_review.services.key_insight_award import suggested_outcome
from ai_peer_review.services.key_insight_points import (
    RunOutput,
    apply_run_output,
    current_points_prompt_text,
    parse_run_output,
)
from ai_peer_review.services.review_bounty_points import (
    list_open_points_in_bounty_text,
    send_new_points_to_review,
)
from feed.serializers import RelatedWorkSerializer
from purchase.models import Grant, GrantApplication, Purchase
from reputation.distributions import Distribution as Dist
from reputation.distributor import Distributor
from reputation.models import Bounty, BountyFee
from reputation.serializers import DynamicBountySerializer
from researchhub_comment.constants.rh_comment_content_types import TIPTAP
from researchhub_comment.models import RhCommentModel
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
)
from review.models import Review
from user.related_models.user_model import FOUNDATION_EMAIL
from user.tests.helpers import (
    create_hub_editor,
    create_random_authenticated_user,
    create_user,
)

ON = override_settings(AI_REVIEW_EDITOR_FLOW="on")


def block(item_id, verdict, *paragraphs):
    nodes = [
        {
            "type": "sectionHeader",
            "attrs": {
                "sectionId": f"key_insight:{item_id}",
                "title": "Point",
                "keyInsightItemId": item_id,
                "verdict": verdict,
            },
        }
    ]
    nodes.extend(
        {"type": "paragraph", "content": [{"type": "text", "text": text}]}
        for text in paragraphs
    )
    return nodes


def doc(*blocks):
    return {"type": "doc", "content": [node for b in blocks for node in b]}


class ParseAnswersTests(PlainTestCase):
    def test_each_block_takes_the_text_up_to_the_next_header(self):
        # Arrange
        content = doc(
            [{"type": "paragraph", "content": [{"type": "text", "text": "Intro"}]}],
            block(1, "agree", "First.", "Second."),
            [{"type": "sectionHeader", "attrs": {"sectionId": "overall"}}],
            [{"type": "paragraph", "content": [{"type": "text", "text": "Other"}]}],
            block("2", "disagree", "No."),
        )

        # Act
        answers = parse_answers(content)

        # Assert
        self.assertEqual(
            [(a.item_id, a.verdict, a.note) for a in answers],
            [(1, "agree", "First.\n\nSecond."), (2, "disagree", "No.")],
        )

    def test_majority_pre_sets_the_outcome_and_a_tie_nothing(self):
        # Arrange
        def checks(*verdicts):
            return [MagicMock(verdict=v) for v in verdicts]

        # Act / Assert
        self.assertEqual(suggested_outcome(checks("agree", "partly")), "confirmed")
        self.assertEqual(
            suggested_outcome(checks("disagree", "disagree", "agree")),
            "not_confirmed",
        )
        self.assertIsNone(suggested_outcome(checks("agree", "disagree")))
        self.assertIsNone(suggested_outcome([]))


class AnswersTestBase(APITestCase):
    def setUp(self):
        create_user(email="bank@researchhub.com")
        self.foundation = create_user(email=FOUNDATION_EMAIL)
        self.reviewer = create_random_authenticated_user("raa_reviewer")
        self.author = create_random_authenticated_user("raa_author")
        BountyFee.objects.create(rh_pct=0.07, dao_pct=0.02)
        Distributor(
            Dist("REWARD", 1_000_000, give_rep=False),
            self.foundation,
            self.foundation,
            time.time(),
            self.foundation,
        ).distribute()
        grant_post = create_post(created_by=self.foundation, document_type=GRANT)
        grant = Grant.objects.create(
            created_by=self.foundation,
            unified_document=grant_post.unified_document,
            amount=Decimal(10000),
            description="RFP",
            status=Grant.OPEN,
        )
        self.post = create_post(
            created_by=self.author, document_type=PREREGISTRATION, title="Proposal"
        )
        GrantApplication.objects.create(
            grant=grant, preregistration_post=self.post, applicant=self.author
        )
        self.review = ProposalReview.objects.create(
            unified_document=self.post.unified_document,
            grant=grant,
            status=Status.COMPLETED,
        )
        self.key_insight = ProposalKeyInsight.objects.create(
            proposal_review=self.review, status=Status.COMPLETED
        )
        self.one = self._item("One")
        self.two = self._item("Two")

    def _item(self, label):
        return ProposalKeyInsightItem.objects.create(
            key_insight=self.key_insight,
            item_type=KeyInsightItemType.WEAKNESS,
            label=label,
            state=KeyInsightItemState.NEEDS_REVIEW,
        )

    def _comments_url(self, action):
        return f"/api/researchhubpost/{self.post.id}/comments/{action}/"

    def _open_bounty(self):
        self.client.force_authenticate(self.foundation)
        response = self.client.post(
            self._comments_url("create_comment_with_bounty"),
            {
                "comment_content_json": {"ops": [{"insert": "Please check."}]},
                "amount": 100,
                "bounty_type": Bounty.Type.REVIEW,
                "key_insight_item_ids": [self.one.id, self.two.id],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        return Bounty.objects.get(unified_document=self.post.unified_document)

    def _post_review(self, user, content):
        self.client.force_authenticate(user)
        return self.client.post(
            self._comments_url("create_rh_comment"),
            {
                "comment_content_json": content,
                "comment_content_type": "TIPTAP",
                "thread_type": "REVIEW",
                "comment_type": "REVIEW",
            },
            format="json",
        )

    def _full_review(self):
        return doc(
            block(self.one.id, "agree", "The test is named in Methods."),
            block(self.two.id, "disagree", "The sample is justified."),
        )

    def _award(self, bounty, comment_id, outcomes=None):
        self.client.force_authenticate(self.foundation)
        solutions = [
            {"content_type": "rhcommentmodel", "object_id": comment_id, "amount": 100}
        ]
        body = solutions
        if outcomes is not None:
            body = {"solutions": solutions, "key_insight_outcomes": outcomes}
        return self.client.post(
            f"/api/bounty/{bounty.id}/approve_bounty/", body, format="json"
        )


class AnswersAndAwardTests(AnswersTestBase):
    @ON
    def test_review_answers_are_saved_from_the_review_text(self):
        # Arrange
        self._open_bounty()

        # Act
        response = self._post_review(self.reviewer, self._full_review())

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        checks = {c.item_id: c for c in KeyInsightCheck.objects.all()}
        self.assertEqual(checks[self.one.id].verdict, KeyInsightVerdict.AGREE)
        self.assertEqual(checks[self.two.id].note, "The sample is justified.")
        self.assertEqual(checks[self.one.id].user, self.reviewer)

    @ON
    def test_editing_the_review_rebuilds_its_answers(self):
        # Arrange
        self._open_bounty()
        comment_id = self._post_review(self.reviewer, self._full_review()).data["id"]
        edited = doc(
            block(self.one.id, "partly", "Partly named."),
            block(self.two.id, "disagree", "Still justified."),
        )

        # Act
        response = self.client.patch(
            self._comments_url(comment_id),
            {"comment_content_json": edited},
            format="json",
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        check = KeyInsightCheck.objects.get(item=self.one)
        self.assertEqual(
            (check.verdict, check.note), (KeyInsightVerdict.PARTLY, "Partly named.")
        )

    @ON
    def test_a_point_can_be_skipped(self):
        # Arrange
        self._open_bounty()

        # Act
        response = self._post_review(
            self.reviewer, doc(block(self.one.id, "partly", "Half of it."))
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            list(KeyInsightCheck.objects.values_list("item_id", flat=True)),
            [self.one.id],
        )

    @ON
    def test_a_skipped_block_is_left_out(self):
        # Arrange
        self._open_bounty()
        content = doc(block(self.one.id, None), block(self.two.id, "agree", "Ok"))

        # Act
        response = self._post_review(self.reviewer, content)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            list(KeyInsightCheck.objects.values_list("item_id", flat=True)),
            [self.two.id],
        )

    @ON
    def test_valid_needs_no_note(self):
        # Arrange
        self._open_bounty()

        # Act
        response = self._post_review(self.reviewer, doc(block(self.one.id, "agree")))

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        check = KeyInsightCheck.objects.get(item=self.one)
        self.assertEqual((check.verdict, check.note), (KeyInsightVerdict.AGREE, ""))

    @ON
    def test_a_review_needs_one_answer_and_notes_on_doubts(self):
        # Arrange
        self._open_bounty()
        all_skipped = doc(block(self.one.id, None), block(self.two.id, None))
        partly_no_note = doc(block(self.one.id, "partly"))
        not_valid_no_note = doc(block(self.one.id, "disagree"))
        bad_verdict = doc(block(self.one.id, "maybe", "Hm."))

        # Act
        responses = [
            self._post_review(self.reviewer, content)
            for content in (all_skipped, partly_no_note, not_valid_no_note, bad_verdict)
        ]

        # Assert
        for response in responses:
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(RhCommentModel.objects.filter(comment_type="REVIEW").exists())

    @ON
    def test_the_proposals_author_cannot_answer(self):
        # Arrange
        self._open_bounty()

        # Act
        response = self._post_review(self.author, self._full_review())

        # Assert
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(KeyInsightCheck.objects.exists())

    def test_answers_are_refused_while_the_setting_is_off(self):
        # Arrange: points left in review from a pilot
        for item in (self.one, self.two):
            item.state = KeyInsightItemState.IN_REVIEW
            item.save()

        # Act
        response = self._post_review(self.reviewer, self._full_review())

        # Assert
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_a_review_without_blocks_is_saved_as_before(self):
        # Act
        response = self._post_review(
            self.reviewer,
            doc([{"type": "paragraph", "content": [{"type": "text", "text": "Ok"}]}]),
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @ON
    def test_removed_review_drops_its_answers(self):
        # Arrange
        self._open_bounty()
        comment_id = self._post_review(self.reviewer, self._full_review()).data["id"]
        comment = RhCommentModel.objects.get(pk=comment_id)

        # Act
        comment.is_removed = True
        comment.save()

        # Assert
        self.assertFalse(KeyInsightCheck.objects.exists())

    @ON
    @patch.object(tasks.summarize_awarded_answers, "delay")
    def test_award_saves_outcomes(self, _summaries):
        # Arrange
        bounty = self._open_bounty()
        comment_id = self._post_review(self.reviewer, self._full_review()).data["id"]

        # Act
        response = self._award(
            bounty,
            comment_id,
            [
                {"item_id": self.one.id, "outcome": "confirmed"},
                {"item_id": self.two.id, "outcome": "not_confirmed"},
            ],
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.one.refresh_from_db()
        self.two.refresh_from_db()
        self.key_insight.refresh_from_db()
        self.assertEqual(self.one.state, KeyInsightItemState.CONFIRMED)
        self.assertEqual(self.two.state, KeyInsightItemState.NOT_CONFIRMED)
        self.assertEqual(self.one.decided_by, self.foundation)

    @ON
    def test_award_without_every_outcome_pays_nothing(self):
        # Arrange
        bounty = self._open_bounty()
        comment_id = self._post_review(self.reviewer, self._full_review()).data["id"]
        holding = bounty.escrow.amount_holding

        # Act
        old_body = self._award(bounty, comment_id)
        one_only = self._award(
            bounty, comment_id, [{"item_id": self.one.id, "outcome": "confirmed"}]
        )
        still_open = self._award(
            bounty,
            comment_id,
            [
                {"item_id": self.one.id, "outcome": "still_open"},
                {"item_id": self.two.id, "outcome": "confirmed"},
            ],
        )

        # Assert
        for response in (old_body, one_only, still_open):
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        bounty.escrow.refresh_from_db()
        self.assertEqual(bounty.escrow.amount_holding, holding)
        self.one.refresh_from_db()
        self.assertEqual(self.one.state, KeyInsightItemState.IN_REVIEW)

    @ON
    @patch.object(tasks.summarize_awarded_answers, "delay")
    def test_award_leaves_unanswered_points_to_the_editor(self, _summaries):
        # Arrange
        bounty = self._open_bounty()
        comment_id = self._post_review(
            self.reviewer, doc(block(self.one.id, "agree", "Named."))
        ).data["id"]

        # Act
        response = self._award(
            bounty, comment_id, [{"item_id": self.one.id, "outcome": "confirmed"}]
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.one.refresh_from_db()
        self.two.refresh_from_db()
        self.assertEqual(self.one.state, KeyInsightItemState.CONFIRMED)
        self.assertEqual(self.two.state, KeyInsightItemState.NEEDS_REVIEW)
        self.assertIsNone(self.two.bounty_id)

    @ON
    def test_award_without_an_answered_points_outcome_pays_nothing(self):
        # Arrange
        bounty = self._open_bounty()
        comment_id = self._post_review(
            self.reviewer, doc(block(self.one.id, "agree", "Named."))
        ).data["id"]
        holding = bounty.escrow.amount_holding

        # Act
        response = self._award(
            bounty, comment_id, [{"item_id": self.two.id, "outcome": "confirmed"}]
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        bounty.escrow.refresh_from_db()
        self.assertEqual(bounty.escrow.amount_holding, holding)

    def test_award_after_the_setting_is_off_gives_the_points_back(self):
        # Arrange: points went on the bounty during the pilot
        with ON:
            bounty = self._open_bounty()
        comment_id = self._post_review(
            self.reviewer,
            doc([{"type": "paragraph", "content": [{"type": "text", "text": "Ok"}]}]),
        ).data["id"]

        # Act
        response = self._award(bounty, comment_id)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.one.refresh_from_db()
        self.assertEqual(self.one.state, KeyInsightItemState.NEEDS_REVIEW)
        self.assertIsNone(self.one.bounty)


class ResolvedInReviewTests(AnswersTestBase):
    """An editor accepts the AI's fix on a point while it is in review."""

    def setUp(self):
        super().setUp()
        self.editor, _hub = create_hub_editor("raa_editor", "raa_hub")

    def _resolve(self, item):
        item.refresh_from_db()
        item.fix_suggested_at = timezone.now()
        item.fix_note = "The update names the test."
        item.save()
        self.client.force_authenticate(self.editor)
        response = self.client.patch(
            f"/api/ai_peer_review/key-insight-items/{item.id}/",
            {"fix": "accept"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @ON
    @patch.object(tasks.summarize_awarded_answers, "delay")
    def test_award_needs_no_outcome_for_the_resolved_point(self, _summaries):
        # Arrange
        bounty = self._open_bounty()
        comment_id = self._post_review(self.reviewer, self._full_review()).data["id"]
        self._resolve(self.one)

        # Act
        response = self._award(
            bounty, comment_id, [{"item_id": self.two.id, "outcome": "confirmed"}]
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.one.refresh_from_db()
        self.two.refresh_from_db()
        self.assertEqual(self.one.state, KeyInsightItemState.CLEAR)
        self.assertEqual(self.one.inactive_reason, "resolved")
        self.assertEqual(self.two.state, KeyInsightItemState.CONFIRMED)

    @ON
    def test_award_naming_the_resolved_point_pays_nothing(self):
        # Arrange: the award modal was opened before the fix was accepted
        bounty = self._open_bounty()
        comment_id = self._post_review(self.reviewer, self._full_review()).data["id"]
        holding = bounty.escrow.amount_holding
        self._resolve(self.one)

        # Act
        response = self._award(
            bounty,
            comment_id,
            [
                {"item_id": self.one.id, "outcome": "confirmed"},
                {"item_id": self.two.id, "outcome": "confirmed"},
            ],
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        bounty.escrow.refresh_from_db()
        self.assertEqual(bounty.escrow.amount_holding, holding)
        self.two.refresh_from_db()
        self.assertEqual(self.two.state, KeyInsightItemState.IN_REVIEW)

    @ON
    def test_bounty_whose_points_were_all_resolved_awards_as_before(self):
        # Arrange
        bounty = self._open_bounty()
        comment_id = self._post_review(
            self.reviewer,
            doc([{"type": "paragraph", "content": [{"type": "text", "text": "Ok"}]}]),
        ).data["id"]
        self._resolve(self.one)
        self._resolve(self.two)

        # Act
        response = self._award(bounty, comment_id)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        bounty.refresh_from_db()
        self.assertEqual(bounty.status, Bounty.CLOSED)
        self.one.refresh_from_db()
        self.assertEqual(self.one.state, KeyInsightItemState.CLEAR)
        self.assertEqual(self.one.bounty_id, bounty.id)

    @ON
    def test_a_review_with_a_block_for_the_resolved_point_is_saved(self):
        # Arrange
        self._open_bounty()
        self._resolve(self.one)

        # Act
        response = self._post_review(self.reviewer, self._full_review())

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            list(KeyInsightCheck.objects.values_list("item_id", flat=True)),
            [self.two.id],
        )

    @ON
    def test_a_review_needs_no_answer_for_the_resolved_point(self):
        # Arrange
        self._open_bounty()
        self._resolve(self.one)

        # Act
        response = self._post_review(
            self.reviewer, doc(block(self.two.id, "agree", "Justified."))
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @ON
    def test_the_bounty_lists_the_resolved_point(self):
        # Arrange
        bounty = self._open_bounty()
        self._resolve(self.one)

        # Act
        data = DynamicBountySerializer(
            bounty, _include_fields=["id", "resolved_key_insight_points"]
        ).data

        # Assert
        self.assertEqual(
            data["resolved_key_insight_points"], [{"id": self.one.id, "label": "One"}]
        )

    def _bounty_text(self, bounty):
        comment = RhCommentModel.objects.get(pk=bounty.item_object_id)
        return comment, json.dumps(comment.comment_content_json)

    @ON
    def test_the_bounty_text_asks_only_about_open_points(self):
        # Arrange
        bounty = self._open_bounty()
        self._opened_at = RhCommentModel.objects.get(
            pk=bounty.item_object_id
        ).updated_date

        # Act
        self._resolve(self.one)

        # Assert
        comment, text = self._bounty_text(bounty)
        self.assertIn("Please check.", text)
        self.assertIn("Reviewers are asked to check these points:", text)
        self.assertIn("Two", text)
        self.assertNotIn("One", text)
        self.assertEqual(comment.updated_date, self._opened_at)
        stored = json.loads(comment.comment_content_src.read())
        self.assertEqual(stored, comment.comment_content_json)

    @ON
    def test_the_bounty_text_drops_the_list_once_every_point_is_resolved(self):
        # Arrange
        bounty = self._open_bounty()

        # Act
        self._resolve(self.one)
        self._resolve(self.two)

        # Assert
        _comment, text = self._bounty_text(bounty)
        self.assertIn("Please check.", text)
        self.assertNotIn("Reviewers are asked", text)

    @ON
    def test_a_tiptap_bounty_text_asks_only_about_open_points(self):
        # Arrange
        self.client.force_authenticate(self.foundation)
        response = self.client.post(
            self._comments_url("create_comment_with_bounty"),
            {
                "comment_content_type": TIPTAP,
                "comment_content_json": {
                    "type": "doc",
                    "content": [
                        {
                            "type": "paragraph",
                            "content": [{"type": "text", "text": "Please check."}],
                        }
                    ],
                },
                "amount": 100,
                "bounty_type": Bounty.Type.REVIEW,
                "key_insight_item_ids": [self.one.id, self.two.id],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        bounty = Bounty.objects.get(unified_document=self.post.unified_document)

        # Act
        self._resolve(self.one)

        # Assert
        _comment, text = self._bounty_text(bounty)
        self.assertIn("Please check.", text)
        self.assertIn("Two", text)
        self.assertNotIn("One", text)

    @ON
    def test_the_resolved_point_cannot_be_decided_or_go_on_a_new_bounty(self):
        # Arrange
        bounty = self._open_bounty()
        self._post_review(self.reviewer, self._full_review())
        self._resolve(self.one)
        bounty.status = Bounty.EXPIRED
        bounty.save()

        # Act
        self.client.force_authenticate(self.foundation)
        decide = self.client.post(
            f"/api/ai_peer_review/proposal-review/{self.review.id}/decide/",
            {
                "key_insight_outcomes": [
                    {"item_id": self.one.id, "outcome": "confirmed"}
                ]
            },
            format="json",
        )
        reopen = self.client.post(
            self._comments_url("create_comment_with_bounty"),
            {
                "comment_content_json": {"ops": [{"insert": "Again."}]},
                "amount": 100,
                "bounty_type": Bounty.Type.REVIEW,
                "key_insight_item_ids": [self.one.id],
            },
            format="json",
        )

        # Assert
        self.assertEqual(decide.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(reopen.status_code, status.HTTP_400_BAD_REQUEST)


class RemovedInReviewTests(AnswersTestBase):
    def setUp(self):
        super().setUp()
        self.editor, _ = create_hub_editor("rir_editor", "rir_hub")

    def _set_state(self, item, state):
        self.client.force_authenticate(self.editor)
        response = self.client.patch(
            f"/api/ai_peer_review/key-insight-items/{item.id}/",
            {"state": state},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @ON
    def test_the_bounty_text_follows_removed_and_restored_points(self):
        # Arrange
        bounty = self._open_bounty()
        intro = "Reviewers are asked to check these points:"

        # Act
        self._set_state(self.one, "removed")
        self._set_state(self.two, "removed")
        without = json.dumps(
            RhCommentModel.objects.get(pk=bounty.item_object_id).comment_content_json
        )
        self._set_state(self.one, "clear")
        restored = json.dumps(
            RhCommentModel.objects.get(pk=bounty.item_object_id).comment_content_json
        )

        # Assert
        self.assertNotIn(intro, without)
        self.assertIn("Please check.", restored)
        self.assertIn(intro, restored)
        self.assertIn("One", restored)
        self.assertNotIn("Two", restored)

    @ON
    def test_a_deleted_review_does_not_answer_a_restored_point(self):
        # Arrange
        self._open_bounty()
        comment_id = self._post_review(self.reviewer, self._full_review()).data["id"]
        self._set_state(self.one, "removed")
        comment = RhCommentModel.objects.get(pk=comment_id)
        comment.is_removed = True
        comment.save()

        # Act
        self._set_state(self.one, "clear")

        # Assert
        self.assertFalse(KeyInsightCheck.objects.exists())

    @ON
    def test_an_answer_edited_while_its_point_is_removed_is_saved(self):
        # Arrange
        self._open_bounty()
        comment_id = self._post_review(self.reviewer, self._full_review()).data["id"]
        self._set_state(self.one, "removed")
        edited = doc(
            block(self.one.id, "partly", "Only the first test is named."),
            block(self.two.id, "disagree", "The sample is justified."),
        )

        # Act
        self.client.force_authenticate(self.reviewer)
        response = self.client.patch(
            self._comments_url(comment_id),
            {"comment_content_json": edited},
            format="json",
        )
        self._set_state(self.one, "clear")

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        check = self.one.checks.get()
        self.assertEqual(check.verdict, KeyInsightVerdict.PARTLY)
        self.assertEqual(check.note, "Only the first test is named.")

    @ON
    @patch.object(tasks.summarize_awarded_answers, "delay")
    def test_award_pays_the_reviewer_without_the_removed_point(self, _summaries):
        # Arrange
        bounty = self._open_bounty()
        comment_id = self._post_review(self.reviewer, self._full_review()).data["id"]
        self._set_state(self.one, "removed")

        # Act
        response = self._award(
            bounty, comment_id, [{"item_id": self.two.id, "outcome": "confirmed"}]
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.one.refresh_from_db()
        self.assertEqual(self.one.state, KeyInsightItemState.REMOVED)
        self.assertEqual(self.one.checks.count(), 1)


class StarReviewTests(AnswersTestBase):
    def _star_review(self):
        comment_id = self._post_review(
            self.reviewer,
            doc([{"type": "paragraph", "content": [{"type": "text", "text": "Ok"}]}]),
        ).data["id"]
        ud_id = self.post.unified_document_id
        response = self.client.post(
            f"/api/researchhub_unified_document/{ud_id}/review/",
            {"score": 2, "content_type": "rhcommentmodel", "object_id": comment_id},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        return Review.objects.get(object_id=comment_id)

    def _ai_review(self, score):
        comment = RhCommentModel.objects.get(
            id=self._post_review(
                self.foundation,
                doc(
                    [{"type": "paragraph", "content": [{"type": "text", "text": "AI"}]}]
                ),
            ).data["id"]
        )
        return Review.objects.create(
            created_by=self.foundation,
            content_type=ContentType.objects.get_for_model(RhCommentModel),
            object_id=comment.id,
            unified_document=self.post.unified_document,
            score=score,
            is_assessed=True,
        )

    @ON
    def test_a_tipped_star_review_stays_out_of_the_average(self):
        # Arrange
        self._ai_review(4)
        review = self._star_review()

        # Act
        Purchase.objects.create(
            user=self.foundation,
            content_type=review.content_type,
            object_id=review.object_id,
            purchase_type=Purchase.BOOST,
            purchase_method=Purchase.OFF_CHAIN,
            paid_status=Purchase.PAID,
            amount=10,
        )

        # Assert
        review.refresh_from_db()
        self.assertTrue(review.is_assessed)
        ud = self.post.unified_document
        expected = {"avg": 4, "count": 2}
        self.assertEqual(ud.get_review_details(), expected)
        self.assertEqual(type(ud).get_review_details_by_id([ud.id]), {ud.id: expected})
        self.assertEqual(RelatedWorkSerializer().get_review_metrics(ud), expected)

    def test_with_the_setting_off_a_star_review_counts(self):
        # Act
        review = self._star_review()

        # Assert
        self.assertTrue(review.counts_in_score)

    @ON
    def test_a_star_review_cannot_be_awarded_while_points_are_in_review(self):
        # Arrange
        bounty = self._open_bounty()
        review = self._star_review()
        holding = bounty.escrow.amount_holding

        # Act
        response = self._award(bounty, review.object_id, [])

        # Assert
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        bounty.escrow.refresh_from_db()
        self.assertEqual(bounty.escrow.amount_holding, holding)


class NewPointsToReviewTests(AnswersTestBase):
    """A weakness a later key insights run adds goes to review."""

    def _new_point(self, label):
        return ProposalKeyInsightItem.objects.create(
            key_insight=self.key_insight,
            item_type=KeyInsightItemType.WEAKNESS,
            label=label,
            reviewer_question="Is the budget within the cap?",
        )

    @ON
    def test_it_joins_the_open_bounty_and_its_text(self):
        # Arrange
        bounty = self._open_bounty()
        comment = RhCommentModel.objects.get(pk=bounty.item_object_id)
        opened_at = comment.updated_date
        point = self._new_point("Budget over cap")

        # Act
        joined = send_new_points_to_review(self.review, [point.id])
        list_open_points_in_bounty_text(joined)

        # Assert
        point.refresh_from_db()
        self.assertEqual(joined, bounty.id)
        self.assertEqual(point.state, KeyInsightItemState.IN_REVIEW)
        self.assertEqual(point.bounty_id, bounty.id)
        comment.refresh_from_db()
        text = json.dumps(comment.comment_content_json)
        for label in ("One", "Two", "Budget over cap", "Is the budget within the cap?"):
            self.assertIn(label, text)
        self.assertEqual(comment.updated_date, opened_at)

    @ON
    def test_without_an_open_bounty_it_waits_for_the_next_one(self):
        # Arrange
        point = self._new_point("Budget over cap")

        # Act
        joined = send_new_points_to_review(self.review, [point.id])

        # Assert
        point.refresh_from_db()
        self.assertIsNone(joined)
        self.assertEqual(point.state, KeyInsightItemState.NEEDS_REVIEW)
        self.assertIsNone(point.bounty_id)


@patch("ai_peer_review.services.key_insight_check_summary_service.BedrockLLMService")
class AnswerSummaryTests(AnswersTestBase):
    @ON
    @patch.object(tasks.summarize_awarded_answers, "delay")
    def test_awarded_answers_get_a_summary(self, _delay, mock_llm):
        # Arrange
        mock_llm.return_value.invoke.return_value = "  The test is named. "
        bounty = self._open_bounty()
        comment_id = self._post_review(self.reviewer, self._full_review()).data["id"]
        self._award(
            bounty,
            comment_id,
            [
                {"item_id": self.one.id, "outcome": "confirmed"},
                {"item_id": self.two.id, "outcome": "not_confirmed"},
            ],
        )

        # Act
        tasks.summarize_awarded_answers(bounty.id)

        # Assert
        summaries = set(KeyInsightCheck.objects.values_list("summary", flat=True))
        self.assertEqual(summaries, {"The test is named."})

    @ON
    @patch.object(tasks.summarize_awarded_answers, "delay")
    def test_answers_of_reviews_not_awarded_get_none(self, _delay, mock_llm):
        # Arrange
        self._open_bounty()
        self._post_review(self.reviewer, self._full_review())

        # Act
        tasks.summarize_missing_answer_summaries()

        # Assert
        mock_llm.return_value.invoke.assert_not_called()


class DecidedPointNoteTests(PlainTestCase):
    def test_decided_points_are_listed_as_decided(self):
        # Arrange
        item = MagicMock(
            id=1,
            item_type="weakness",
            state=KeyInsightItemState.NOT_CONFIRMED,
            label="L",
            description="D",
            section=None,
            reviewer_question="Q?",
        )

        # Act
        text = current_points_prompt_text([item])

        # Assert
        self.assertIn("decided (not confirmed)", text)

    def test_ai_note_is_read_from_a_keep_entry(self):
        # Act
        output = parse_run_output(
            {"current": [{"id": 3, "action": "keep", "ai_note": " Reviewers agree. "}]},
            [],
        )

        # Assert
        self.assertEqual(output.notes, {3: "Reviewers agree."})


class DecidedPointRunTests(AnswersTestBase):
    def test_a_run_adds_a_note_to_a_decided_point_and_keeps_its_text(self):
        # Arrange
        self.one.state = KeyInsightItemState.CONFIRMED
        self.one.save()

        # Act
        apply_run_output(
            self.key_insight,
            RunOutput(
                notes={self.one.id: "Reviewers agree."},
                updates={
                    self.one.id: parse_run_output(
                        {"new_weaknesses": [{"label": "New"}]}, []
                    ).new_weaknesses[0]
                },
            ),
            self.one.created_date,
        )

        # Assert
        self.one.refresh_from_db()
        self.assertEqual(self.one.ai_note, "Reviewers agree.")
        self.assertEqual(self.one.label, "One")


class DecidePointsTests(AnswersTestBase):
    def _decide(self, user, outcomes):
        self.client.force_authenticate(user)
        return self.client.post(
            f"/api/ai_peer_review/proposal-review/{self.review.id}/decide/",
            {"key_insight_outcomes": outcomes},
            format="json",
        )

    def _answered_bounty(self):
        bounty = self._open_bounty()
        comment_id = self._post_review(self.reviewer, self._full_review()).data["id"]
        return bounty, comment_id

    @ON
    @patch.object(tasks.summarize_decided_answers, "delay")
    def test_points_are_decided_after_the_bounty_expired(self, _delay):
        # Arrange
        bounty, _comment_id = self._answered_bounty()
        bounty.close(Bounty.EXPIRED)

        # Act
        response = self._decide(
            self.foundation, [{"item_id": self.one.id, "outcome": "confirmed"}]
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.one.refresh_from_db()
        self.two.refresh_from_db()
        self.key_insight.refresh_from_db()
        self.assertEqual(self.one.state, KeyInsightItemState.CONFIRMED)
        self.assertEqual(self.one.decided_by, self.foundation)
        self.assertEqual(self.two.state, KeyInsightItemState.NEEDS_REVIEW)

    @ON
    @patch.object(tasks.summarize_decided_answers, "delay")
    def test_points_on_an_open_bounty_are_decided_without_closing_it(self, _delay):
        # Arrange
        bounty, _comment_id = self._answered_bounty()

        # Act
        response = self._decide(
            self.foundation,
            [
                {"item_id": self.one.id, "outcome": "confirmed"},
                {"item_id": self.two.id, "outcome": "not_confirmed"},
            ],
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        bounty.refresh_from_db()
        self.key_insight.refresh_from_db()
        self.assertEqual(bounty.status, Bounty.OPEN)

    @ON
    @patch.object(tasks.summarize_decided_answers, "delay")
    def test_a_point_without_answers_can_be_decided(self, _delay):
        # Arrange
        self._open_bounty()

        # Act
        response = self._decide(
            self.foundation, [{"item_id": self.one.id, "outcome": "confirmed"}]
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.one.refresh_from_db()
        self.assertEqual(self.one.state, KeyInsightItemState.CONFIRMED)

    @ON
    def test_only_who_can_award_decides(self):
        # Arrange
        self._answered_bounty()

        # Act
        response = self._decide(
            self.reviewer, [{"item_id": self.one.id, "outcome": "confirmed"}]
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_refused_while_the_setting_is_off(self):
        # Act
        response = self._decide(
            self.foundation, [{"item_id": self.one.id, "outcome": "confirmed"}]
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @ON
    @patch(
        "ai_peer_review.services.key_insight_check_summary_service.BedrockLLMService"
    )
    @patch.object(tasks.summarize_decided_answers, "delay")
    def test_answers_of_a_tipped_review_get_a_summary(self, _delay, mock_llm):
        # Arrange
        mock_llm.return_value.invoke.return_value = "Named in Methods."
        bounty, comment_id = self._answered_bounty()
        bounty.close(Bounty.EXPIRED)
        Purchase.objects.create(
            user=self.foundation,
            content_type=ContentType.objects.get_for_model(RhCommentModel),
            object_id=comment_id,
            purchase_method=Purchase.OFF_CHAIN,
            purchase_type=Purchase.BOOST,
            amount="10",
        )
        self._decide(
            self.foundation, [{"item_id": self.one.id, "outcome": "confirmed"}]
        )

        # Act
        tasks.summarize_decided_answers(self.review.id)

        # Assert
        check = KeyInsightCheck.objects.get(item=self.one)
        self.assertEqual(check.summary, "Named in Methods.")
        self.assertIsNone(KeyInsightCheck.objects.get(item=self.two).summary)
