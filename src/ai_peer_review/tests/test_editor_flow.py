from decimal import Decimal
from unittest import TestCase as PlainTestCase
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from ai_peer_review import tasks
from ai_peer_review.models import (
    KeyInsightInactiveReason,
    KeyInsightItemState,
    KeyInsightItemType,
    ProposalKeyInsight,
    ProposalKeyInsightItem,
    ProposalReview,
    Status,
)
from ai_peer_review.services.editor_flow import editor_flow_enabled, merge_facts
from ai_peer_review.services.proposal_review_service import proposal_input_hash
from ai_peer_review.services.review_bounty_points import resolved_points_of_bounty
from purchase.models import Grant, GrantApplication
from reputation.models import Bounty, Escrow
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
)
from user.related_models.user_model import FOUNDATION_EMAIL
from user.tests.helpers import create_hub_editor, create_random_authenticated_user

ON = override_settings(AI_REVIEW_EDITOR_FLOW="on")


class EditorFlowTestBase(APITestCase):
    def setUp(self):
        cache.clear()
        self.author = create_random_authenticated_user("ef_author")
        self.editor, _hub = create_hub_editor("ef_editor", "ef_hub")
        self.stranger = create_random_authenticated_user("ef_stranger")
        grant_post = create_post(created_by=self.editor, document_type=GRANT)
        self.grant = Grant.objects.create(
            created_by=self.editor,
            unified_document=grant_post.unified_document,
            amount=Decimal(10000),
            description="RFP",
            status=Grant.OPEN,
        )
        self.post = create_post(
            created_by=self.author, document_type=PREREGISTRATION, title="Proposal"
        )
        GrantApplication.objects.create(
            grant=self.grant, preregistration_post=self.post, applicant=self.author
        )
        self.review = ProposalReview.objects.create(
            unified_document=self.post.unified_document,
            grant=self.grant,
            status=Status.COMPLETED,
            last_input_hash=proposal_input_hash("Old text."),
        )
        self.key_insight = ProposalKeyInsight.objects.create(
            proposal_review=self.review,
            status=Status.COMPLETED,
            facts=[{"label": "Runs", "value": "12 months"}],
        )
        self.point = self._item("Sample size is not justified")

    def tearDown(self):
        cache.clear()

    def _item(self, label, **fields):
        return ProposalKeyInsightItem.objects.create(
            key_insight=self.key_insight,
            item_type=KeyInsightItemType.WEAKNESS,
            label=label,
            **fields,
        )

    def _patch_item(self, user, item, body):
        self.client.force_authenticate(user)
        return self.client.patch(
            f"/api/ai_peer_review/key-insight-items/{item.id}/", body, format="json"
        )

    def _patch_fact(self, user, body):
        self.client.force_authenticate(user)
        return self.client.patch(
            f"/api/ai_peer_review/proposal-review/{self.review.id}/facts/",
            body,
            format="json",
        )


class SettingTests(EditorFlowTestBase):
    def test_off_by_default(self):
        # Act / Assert
        self.assertFalse(editor_flow_enabled(self.review))

    @ON
    def test_on_everywhere(self):
        # Act / Assert
        self.assertTrue(editor_flow_enabled(self.review))

    def test_a_list_of_grants_turns_it_on_for_those_only(self):
        # Act / Assert
        with override_settings(AI_REVIEW_EDITOR_FLOW=f"999, {self.grant.id}"):
            self.assertTrue(editor_flow_enabled(self.review))
        with override_settings(AI_REVIEW_EDITOR_FLOW="999"):
            self.assertFalse(editor_flow_enabled(self.review))

    @ON
    def test_payload_says_whether_it_is_on(self):
        # Act
        self.client.force_authenticate(self.editor)
        response = self.client.get(
            f"/api/ai_peer_review/proposal-review/{self.review.id}/"
        )

        # Assert
        self.assertTrue(response.data["editor_flow_enabled"])


class MarkPointTests(EditorFlowTestBase):
    def test_refused_while_the_setting_is_off(self):
        # Act
        response = self._patch_item(self.editor, self.point, {"state": "needs_review"})

        # Assert
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.point.refresh_from_db()
        self.assertEqual(self.point.state, KeyInsightItemState.CLEAR)

    @ON
    def test_editor_sets_a_question_but_cannot_mark_a_point(self):
        # Act
        question = self._patch_item(
            self.editor, self.point, {"reviewer_question": " Is n justified? "}
        )
        mark = self._patch_item(self.editor, self.point, {"state": "needs_review"})

        # Assert
        self.assertEqual(question.status_code, status.HTTP_200_OK)
        self.assertEqual(mark.status_code, status.HTTP_400_BAD_REQUEST)
        self.point.refresh_from_db()
        self.assertEqual(self.point.state, KeyInsightItemState.CLEAR)
        self.assertEqual(self.point.reviewer_question, "Is n justified?")

    @ON
    def test_authors_and_others_cannot_mark(self):
        # Act
        by_author = self._patch_item(self.author, self.point, {"state": "removed"})
        by_stranger = self._patch_item(self.stranger, self.point, {"state": "removed"})

        # Assert
        self.assertEqual(by_author.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(by_stranger.status_code, status.HTTP_403_FORBIDDEN)

    @ON
    def test_point_in_review_cannot_change(self):
        # Arrange
        item = self._item("In review", state=KeyInsightItemState.IN_REVIEW)

        # Act
        response = self._patch_item(self.editor, item, {"reviewer_question": "New?"})

        # Assert
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @ON
    def test_unknown_state_and_empty_body_are_refused(self):
        # Act
        bad_state = self._patch_item(self.editor, self.point, {"state": "confirmed"})
        empty = self._patch_item(self.editor, self.point, {})

        # Assert
        self.assertEqual(bad_state.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(empty.status_code, status.HTTP_400_BAD_REQUEST)

    @ON
    def test_question_can_be_cleared(self):
        # Arrange
        self.point.reviewer_question = "Old?"
        self.point.save()

        # Act
        self._patch_item(self.editor, self.point, {"reviewer_question": None})

        # Assert
        self.point.refresh_from_db()
        self.assertIsNone(self.point.reviewer_question)

    @ON
    def test_removed_and_retired_points_can_be_restored(self):
        # Arrange
        removed = self._item("Removed", state=KeyInsightItemState.REMOVED)
        retired = self._item(
            "Retired", inactive_reason=KeyInsightInactiveReason.OUTDATED
        )

        # Act
        self._patch_item(self.editor, removed, {"state": "clear"})
        self._patch_item(self.editor, retired, {"state": "clear"})

        # Assert
        removed.refresh_from_db()
        retired.refresh_from_db()
        self.assertTrue(removed.is_active)
        self.assertTrue(retired.is_active)
        self.assertEqual(retired.state, KeyInsightItemState.CLEAR)
        self.assertIsNone(retired.inactive_at)


class AcceptFixTests(EditorFlowTestBase):
    def _fixed(self, label, **fields):
        return self._item(
            label, fix_suggested_at=timezone.now(), fix_note="Now justified.", **fields
        )

    @ON
    def test_accepting_a_fix_in_review_takes_the_point_off_the_bounty(self):
        # Arrange
        bounty = _review_bounty(self.editor, self.post)
        item = self._fixed("In review", state=KeyInsightItemState.IN_REVIEW)
        item.bounty = bounty
        item.save()

        # Act
        response = self._patch_item(self.editor, item, {"fix": "accept"})

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        item.refresh_from_db()
        self.assertEqual(item.state, KeyInsightItemState.CLEAR)
        self.assertEqual(item.inactive_reason, KeyInsightInactiveReason.RESOLVED)
        self.assertIsNone(item.fix_suggested_at)
        self.assertEqual(item.state_changed_by, self.editor)
        # The link stays so the bounty card can say the point was resolved.
        self.assertEqual(item.bounty_id, bounty.id)
        self.assertEqual(
            resolved_points_of_bounty(bounty), [{"id": item.id, "label": "In review"}]
        )

    @ON
    def test_accepting_a_fix_on_a_decided_point_keeps_its_outcome(self):
        # Arrange
        item = self._fixed("Decided", state=KeyInsightItemState.CONFIRMED)

        # Act
        response = self._patch_item(self.editor, item, {"fix": "accept"})

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        item.refresh_from_db()
        self.assertEqual(item.state, KeyInsightItemState.CONFIRMED)
        self.assertEqual(item.inactive_reason, KeyInsightInactiveReason.RESOLVED)

    @ON
    def test_dismissing_a_fix_in_review_leaves_the_point_on_the_bounty(self):
        # Arrange
        item = self._fixed("In review", state=KeyInsightItemState.IN_REVIEW)

        # Act
        response = self._patch_item(self.editor, item, {"fix": "dismiss"})

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        item.refresh_from_db()
        self.assertEqual(item.state, KeyInsightItemState.IN_REVIEW)
        self.assertTrue(item.is_active)
        self.assertEqual(item.fix_note, "")

    @ON
    def test_restoring_a_resolved_point_drops_the_bounty_link(self):
        # Arrange
        bounty = _review_bounty(self.editor, self.post)
        item = self._fixed("In review", state=KeyInsightItemState.IN_REVIEW)
        item.bounty = bounty
        item.save()
        self._patch_item(self.editor, item, {"fix": "accept"})

        # Act
        response = self._patch_item(self.editor, item, {"state": "clear"})

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        item.refresh_from_db()
        self.assertTrue(item.is_active)
        self.assertIsNone(item.bounty_id)
        self.assertEqual(resolved_points_of_bounty(bounty), [])

    def test_bounty_lists_no_resolved_points_while_the_setting_is_off(self):
        # Arrange
        bounty = _review_bounty(self.editor, self.post)
        self._item(
            "Resolved",
            bounty=bounty,
            inactive_reason=KeyInsightInactiveReason.RESOLVED,
        )

        # Act
        with self.assertNumQueries(0):
            points = resolved_points_of_bounty(bounty)

        # Assert
        self.assertEqual(points, [])


def _review_bounty(user, post):
    return Bounty.objects.create(
        created_by=user,
        amount=Decimal(100),
        bounty_type=Bounty.Type.REVIEW,
        unified_document=post.unified_document,
        item_content_type=ContentType.objects.get_for_model(post),
        item_object_id=post.id,
        escrow=Escrow.objects.create(
            created_by=user,
            hold_type=Escrow.BOUNTY,
            content_type=ContentType.objects.get_for_model(post),
            object_id=post.id,
        ),
    )


class RemoveInReviewTests(EditorFlowTestBase):
    def _in_review(self, label="In review"):
        bounty = _review_bounty(self.editor, self.post)
        item = self._item(label, state=KeyInsightItemState.IN_REVIEW, bounty=bounty)
        return item, bounty

    @ON
    @patch(
        "ai_peer_review.services.review_bounty_points.list_open_points_in_bounty_text"
    )
    def test_editor_removes_a_point_in_review(self, mock_list):
        # Arrange
        item, bounty = self._in_review()

        # Act
        response = self._patch_item(self.editor, item, {"state": "removed"})

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        item.refresh_from_db()
        self.assertEqual(item.state, KeyInsightItemState.REMOVED)
        self.assertEqual(item.state_changed_by, self.editor)
        mock_list.assert_called_once_with(bounty.id)

    @ON
    def test_decided_points_cannot_be_removed(self):
        for state in (
            KeyInsightItemState.CONFIRMED,
            KeyInsightItemState.NOT_CONFIRMED,
        ):
            with self.subTest(state=state):
                # Arrange
                item = self._item("Decided", state=state)

                # Act
                response = self._patch_item(self.editor, item, {"state": "removed"})

                # Assert
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @ON
    def test_restored_while_the_bounty_is_open_it_is_back_in_review(self):
        # Arrange
        item, bounty = self._in_review()
        self._patch_item(self.editor, item, {"state": "removed"})

        # Act
        response = self._patch_item(self.editor, item, {"state": "clear"})

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        item.refresh_from_db()
        self.assertEqual(item.state, KeyInsightItemState.IN_REVIEW)
        self.assertEqual(item.bounty_id, bounty.id)

    @ON
    def test_restored_after_the_bounty_closed_it_waits_for_the_next_one(self):
        # Arrange
        item, bounty = self._in_review()
        self._patch_item(self.editor, item, {"state": "removed"})
        Bounty.objects.filter(id=bounty.id).update(status=Bounty.CLOSED)

        # Act
        self._patch_item(self.editor, item, {"state": "clear"})

        # Assert
        item.refresh_from_db()
        self.assertEqual(item.state, KeyInsightItemState.NEEDS_REVIEW)
        self.assertIsNone(item.bounty_id)


class FactTests(EditorFlowTestBase):
    @ON
    def test_author_edits_a_fact(self):
        # Act
        response = self._patch_fact(self.author, {"label": "Runs", "value": "2 years"})

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        fact = response.data["key_insight"]["facts"][0]
        self.assertEqual((fact["label"], fact["value"]), ("Runs", "2 years"))
        self.assertIn("edited_at", fact)
        self.assertNotIn("edited_by_id", fact)

    @ON
    def test_editor_sees_who_edited_and_an_empty_value_hides_the_fact(self):
        # Act
        response = self._patch_fact(self.editor, {"label": "Runs", "value": ""})

        # Assert
        self.assertEqual(response.data["key_insight"]["facts"], [])
        self.key_insight.refresh_from_db()
        self.assertEqual(self.key_insight.facts[0]["edited_by_id"], self.editor.id)

    @ON
    def test_bad_fact_edits_are_refused(self):
        # Act
        stranger = self._patch_fact(self.stranger, {"label": "Runs", "value": "1"})
        label = self._patch_fact(self.author, {"label": "Asks", "value": "$5"})
        long = self._patch_fact(self.author, {"label": "Tests", "value": "x" * 25})

        # Assert
        self.assertEqual(stranger.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(label.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(long.status_code, status.HTTP_400_BAD_REQUEST)

    @ON
    def test_foundation_account_reads_everything_but_cannot_edit_facts(self):
        # Arrange
        foundation = create_random_authenticated_user("ef_foundation")
        foundation.email = FOUNDATION_EMAIL
        foundation.save()

        # Act
        response = self._patch_fact(foundation, {"label": "Runs", "value": "1"})

        # Assert
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class MergeFactsTests(PlainTestCase):
    def test_a_run_keeps_edited_facts(self):
        # Arrange
        stored = [
            {"label": "Tests", "value": "Saliva", "edited_by_id": 3, "edited_at": "x"},
            {"label": "Runs", "value": "1 year"},
        ]
        from_run = [
            {"label": "Runs", "value": "18 months"},
            {"label": "Tests", "value": "Blood test"},
        ]

        # Act
        merged = merge_facts(stored, from_run)

        # Assert
        self.assertEqual(
            [(f["label"], f["value"]) for f in merged],
            [("Runs", "18 months"), ("Tests", "Saliva")],
        )


@patch(
    "ai_peer_review.services.auto_run_guards.get_proposal_markdown",
    return_value="New text.",
)
@patch.object(tasks, "run_proposal_review")
class SaveRerunTests(EditorFlowTestBase):
    @ON
    def test_a_save_re_runs_even_after_an_editor_marked_a_point(self, mock_run, _md):
        # Arrange
        self.point.state = KeyInsightItemState.NEEDS_REVIEW
        self.point.save()

        # Act
        tasks.guarded_run_proposal_review(self.review.id)

        # Assert
        mock_run.assert_called_once()

    @ON
    def test_untouched_points_still_run(self, mock_run, _md):
        # Act
        tasks.guarded_run_proposal_review(self.review.id)

        # Assert
        mock_run.assert_called_once()

    def test_with_the_setting_off_marks_do_not_stop_runs(self, mock_run, _md):
        # Arrange
        self.point.state = KeyInsightItemState.NEEDS_REVIEW
        self.point.save()

        # Act
        tasks.guarded_run_proposal_review(self.review.id)

        # Assert
        mock_run.assert_called_once()


@patch("ai_peer_review.tasks.process_proposal_review_task.delay")
class RerunTests(EditorFlowTestBase):
    def _rerun(self):
        self.client.force_authenticate(self.editor)
        return self.client.post(
            "/api/ai_peer_review/proposal-review/",
            {
                "unified_document_id": self.post.unified_document_id,
                "grant_id": self.grant.id,
                "force": True,
            },
            format="json",
        )

    @ON
    def test_editor_reruns_a_completed_review(self, mock_delay):
        # Act
        response = self._rerun()

        # Assert
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_delay.assert_called_once_with(self.review.id)
        self.review.refresh_from_db()
        self.assertEqual(self.review.status, Status.PENDING)

    def test_with_the_setting_off_force_is_ignored(self, mock_delay):
        # Act
        response = self._rerun()

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["already_exists"])
        mock_delay.assert_not_called()

    @ON
    @override_settings(AI_REVIEW_DAILY_CAP_PER_PROPOSAL=0)
    def test_over_the_cap_the_completed_review_stays(self, mock_delay):
        # Act
        response = self._rerun()

        # Assert
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        mock_delay.assert_not_called()
        self.review.refresh_from_db()
        self.assertEqual(self.review.status, Status.COMPLETED)
