import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.contrib.contenttypes.models import ContentType
from django.test import override_settings
from django.utils import timezone

from ai_peer_review.prompts.proposal_review_prompts import (
    get_proposal_key_insights_system_prompt,
)
from ai_peer_review.services import proposal_key_insights_service
from ai_peer_review.services.key_insight_points import retired_points_prompt_text
from ai_peer_review.services.proposal_key_insights_service import (
    ProposalKeyInsightsService,
)
from ai_peer_review.tests.test_review_answers_and_award import (
    AnswersTestBase,
    block,
    doc,
)
from researchhub_comment.constants.rh_comment_content_types import TIPTAP
from researchhub_comment.constants.rh_comment_thread_types import COMMUNITY_REVIEW
from researchhub_comment.models import RhCommentModel, RhCommentThreadModel
from review.models import Review

ON = override_settings(AI_REVIEW_EDITOR_FLOW="on")


class ReviewHistoryPromptTests(AnswersTestBase):
    def setUp(self):
        super().setUp()
        self.now = timezone.now()
        self.key_insight.last_proposal_text = "# Proposal"
        self.key_insight.save()

    def _assessed_review(self, content, score=0, days_ago=0):
        thread = RhCommentThreadModel.objects.create(
            content_object=self.post, created_by=self.author, updated_by=self.author
        )
        comment = RhCommentModel.objects.create(
            comment_content_json=content,
            comment_content_type=TIPTAP,
            thread=thread,
            created_by=self.reviewer,
            updated_by=self.reviewer,
            comment_type=COMMUNITY_REVIEW,
        )
        RhCommentModel.objects.filter(pk=comment.pk).update(
            created_date=self.now - timedelta(days=days_ago)
        )
        Review.objects.create(
            content_type=ContentType.objects.get_for_model(RhCommentModel),
            object_id=comment.id,
            unified_document=self.post.unified_document,
            created_by=self.reviewer,
            score=score,
            is_assessed=True,
        )
        return comment

    def _prompts(self, text="# Proposal"):
        llm = MagicMock(model_id="test")
        llm.invoke.return_value = json.dumps({"summary_first": "S."})
        with patch.object(
            proposal_key_insights_service, "get_proposal_markdown", return_value=text
        ):
            ProposalKeyInsightsService(llm=llm).run(self.review.id, force=True)
        return llm.invoke.call_args.args

    @ON
    def test_a_verdict_without_a_note_reaches_the_prompt(self):
        # Arrange
        other = [{"type": "paragraph", "content": [{"type": "text", "text": "Intro"}]}]
        self._assessed_review(
            doc(
                other,
                block(self.one.id, "agree"),
                block(self.two.id, "disagree", "It is justified."),
            )
        )

        # Act
        system, user = self._prompts()

        # Assert
        self.assertIn('- weakness "One": Valid\n', user)
        self.assertIn('- weakness "Two": Not valid\n  Note: It is justified.', user)
        self.assertIn("Intro", user)
        self.assertNotIn("score 0", user)
        self.assertIn("### REVIEW HISTORY", system)

    @ON
    def test_an_answer_on_another_rfps_point_keeps_its_note(self):
        # Arrange
        self._assessed_review(doc(block(999999, "partly", "Only for some sites.")))

        # Act
        _system, user = self._prompts()

        # Assert
        self.assertIn('- "Point": Partly valid\n  Note: Only for some sites.', user)

    @ON
    def test_a_point_fixed_after_the_review_is_marked_with_its_date(self):
        # Arrange
        self._assessed_review(doc(block(self.one.id, "agree")), days_ago=5)
        self.one.inactive_reason = "resolved"
        self.one.inactive_at = self.now
        self.one.save()
        fixed = f"fixed in the proposal on {self.now:%Y-%m-%d}"

        # Act
        _system, user = self._prompts()

        # Assert
        self.assertIn(f'- weakness "One": Valid [{fixed}]', user)
        self.assertIn(f"RETIRED POINTS:\n- weakness: One ({fixed})", user)

    @ON
    def test_a_review_older_than_the_last_update_stays_marked_on_later_runs(self):
        # Arrange
        plain = [{"type": "paragraph", "content": [{"type": "text", "text": "Old"}]}]
        self._assessed_review(doc(plain), score=4, days_ago=5)
        mark = "before the latest proposal update was checked"

        # Act
        before = self._prompts()[1]
        reformatted = self._prompts("#  Proposal\n")[1]
        updated = self._prompts("# Proposal\nNew sample size.")[1]
        later = self._prompts("# Proposal\nNew sample size.")[1]

        # Assert
        self.assertNotIn(mark, before)
        self.assertNotIn(mark, reformatted)
        self.assertIn(mark, updated)
        self.assertIn(mark, later)
        self.assertIn("score 4/5", later)

    def test_with_the_flow_off_the_input_is_as_before(self):
        # Arrange
        comment = self._assessed_review(
            doc(block(self.one.id, "agree", "Note.")), score=4, days_ago=5
        )
        self.one.inactive_reason = "resolved"
        self.one.inactive_at = self.now
        self.one.save()

        # Act
        system, user = self._prompts("# Proposal\nNew.")

        # Assert
        self.assertEqual(system, get_proposal_key_insights_system_prompt())
        self.assertNotIn("REVIEW HISTORY", system)
        self.assertIn(
            f"HUMAN REVIEWS:\nReviewer 1 (score 4/5):\n{comment.plain_text}\n", user
        )
        self.assertIn(
            f"RETIRED POINTS:\n{retired_points_prompt_text([self.one])}\n", user
        )
