import json
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from rest_framework import status

from ai_peer_review.models import (
    KeyInsightInactiveReason,
    KeyInsightItemState,
    KeyInsightItemType,
    ProposalKeyInsightItem,
    RecheckStatus,
)
from ai_peer_review.serializers import VIEW_CONTEXT_KEY, ProposalKeyInsightSerializer
from ai_peer_review.services import weakness_recheck_service as service
from ai_peer_review.services.report_access import KeyInsightView
from ai_peer_review.services.weakness_recheck_service import WeaknessRecheckService
from ai_peer_review.tests.test_review_answers_and_award import AnswersTestBase
from user.tests.helpers import create_hub_editor

MARKDOWN = "ai_peer_review.services.weakness_recheck_service.get_proposal_markdown"


PROPOSAL = (
    "## Methods\n\nA power calculation shows that **120 cattle in six herds** "
    "give 80% power to detect a 10% drop in infection."
)
QUOTE = "A power calculation shows that 120 cattle in six herds give 80% power"


def _llm(*fixed_ids, evidence=QUOTE):
    llm = MagicMock()
    llm.model_id = "test-model"
    llm.invoke.return_value = json.dumps(
        {
            "fixed": [
                {"id": i, "reason": "Now in Methods.", "evidence": evidence}
                for i in fixed_ids
            ]
        }
    )
    return llm


@patch(MARKDOWN, return_value=PROPOSAL)
class WeaknessRecheckTests(AnswersTestBase):
    def setUp(self):
        super().setUp()
        cache.clear()
        # ``one`` and ``two`` are weaknesses an editor marked (needs_review).
        self.open_weakness = self._item("Sample size")
        self.open_weakness.state = KeyInsightItemState.CLEAR
        self.open_weakness.save()
        self.strength = ProposalKeyInsightItem.objects.create(
            key_insight=self.key_insight,
            item_type=KeyInsightItemType.STRENGTH,
            label="Clear aims",
        )

    def tearDown(self):
        cache.clear()

    def _refresh(self, *items):
        for item in items:
            item.refresh_from_db()

    def test_a_fixed_weakness_is_only_suggested_never_retired(self, _md):
        # Arrange
        llm = _llm(self.open_weakness.id, self.one.id, self.strength.id)

        # Act
        result = WeaknessRecheckService(llm).run(self.review.id)

        # Assert
        self.assertEqual(result, service.DONE)
        self._refresh(self.open_weakness, self.one, self.two, self.strength)
        self.assertTrue(self.open_weakness.is_active)
        self.assertEqual(self.open_weakness.inactive_reason, "")
        self.assertIsNotNone(self.open_weakness.fix_suggested_at)
        self.assertIn(QUOTE, self.open_weakness.fix_note)
        self.assertEqual(self.one.state, KeyInsightItemState.NEEDS_REVIEW)
        self.assertTrue(self.one.is_active)
        self.assertIsNotNone(self.one.fix_suggested_at)
        self.assertIsNone(self.two.fix_suggested_at)
        self.assertTrue(self.strength.is_active)
        self.key_insight.refresh_from_db()
        self.assertEqual(self.key_insight.recheck_status, RecheckStatus.DONE)
        self.assertIsNotNone(self.key_insight.rechecked_at)
        prompt = llm.invoke.call_args.args[1]
        self.assertIn(f"id {self.open_weakness.id}: Sample size", prompt)
        self.assertNotIn("Clear aims", prompt)

    def test_the_same_text_is_not_checked_twice(self, _md):
        # Arrange
        llm = _llm()
        WeaknessRecheckService(llm).run(self.review.id)

        # Act
        result = WeaknessRecheckService(llm).run(self.review.id)

        # Assert
        self.assertEqual(result, service.UNCHANGED)
        self.assertEqual(llm.invoke.call_count, 1)

    @override_settings(AI_WEAKNESS_RECHECK_DAILY_CAP_PER_PROPOSAL=1)
    def test_the_daily_cap_stops_further_checks(self, md):
        # Arrange
        llm = _llm()
        WeaknessRecheckService(llm).run(self.review.id)
        md.return_value = "Another update."

        # Act
        result = WeaknessRecheckService(llm).run(self.review.id)

        # Assert
        self.assertEqual(result, service.LIMIT)
        self.assertEqual(llm.invoke.call_count, 1)
        self.key_insight.refresh_from_db()
        self.assertEqual(self.key_insight.recheck_status, RecheckStatus.SKIPPED_LIMIT)

    def test_a_bad_answer_changes_nothing(self, _md):
        # Arrange
        llm = _llm()
        llm.invoke.return_value = "not json"

        # Act
        result = WeaknessRecheckService(llm).run(self.review.id)

        # Assert
        self.assertEqual(result, service.FAILED)
        self._refresh(self.open_weakness)
        self.assertTrue(self.open_weakness.is_active)
        self.key_insight.refresh_from_db()
        self.assertEqual(self.key_insight.recheck_status, RecheckStatus.FAILED)

    def test_no_listed_weakness_means_no_call(self, _md):
        # Arrange
        ProposalKeyInsightItem.objects.filter(
            item_type=KeyInsightItemType.WEAKNESS
        ).update(state=KeyInsightItemState.REMOVED)
        llm = _llm()

        # Act
        result = WeaknessRecheckService(llm).run(self.review.id)

        # Assert
        self.assertEqual(result, service.NOTHING_TO_CHECK)
        llm.invoke.assert_not_called()

    def test_a_fix_without_a_real_quote_does_not_count(self, _md):
        # Arrange
        made_up = _llm(self.open_weakness.id, evidence="All reviewer concerns fixed.")
        too_short = _llm(self.one.id, evidence="power calculation")

        # Act
        WeaknessRecheckService(made_up).run(self.review.id)
        cache.clear()
        WeaknessRecheckService(too_short).run(self.review.id)

        # Assert
        self._refresh(self.open_weakness, self.one)
        self.assertTrue(self.open_weakness.is_active)
        self.assertEqual(self.open_weakness.fix_note, "")
        self.assertIsNone(self.one.fix_suggested_at)


@override_settings(AI_REVIEW_EDITOR_FLOW="on")
@patch(MARKDOWN, return_value=PROPOSAL)
class AnswerFixTests(AnswersTestBase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.editor, _hub = create_hub_editor("wr_editor", "wr_hub")
        self.open_weakness = self._item("Sample size")
        self.open_weakness.state = KeyInsightItemState.CLEAR
        self.open_weakness.save()
        markdown = patch(MARKDOWN, return_value=PROPOSAL)
        markdown.start()
        self.addCleanup(markdown.stop)
        WeaknessRecheckService(_llm(self.open_weakness.id, self.one.id)).run(
            self.review.id
        )
        # The check was finished before the update.
        self.key_insight.finished_at = timezone.now()
        self.key_insight.save()

    def tearDown(self):
        cache.clear()

    def _answer(self, item, body, user=None):
        self.client.force_authenticate(user or self.editor)
        return self.client.patch(
            f"/api/ai_peer_review/key-insight-items/{item.id}/", body, format="json"
        )

    def test_accept_resolves_a_suggested_point(self, _md):
        # Act
        response = self._answer(self.one, {"fix": "accept"})

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.one.refresh_from_db()
        self.assertEqual(self.one.inactive_reason, KeyInsightInactiveReason.RESOLVED)
        self.assertIsNone(self.one.fix_suggested_at)
        self.assertEqual(response.data["fix_note"], self.one.fix_note)

    def test_dismiss_keeps_a_suggested_point(self, _md):
        # Act
        response = self._answer(self.one, {"fix": "dismiss"})

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.one.refresh_from_db()
        self.assertTrue(self.one.is_active)
        self.assertIsNone(self.one.fix_suggested_at)
        self.assertEqual(self.one.fix_note, "")

    def test_accept_works_on_a_point_nobody_marked(self, _md):
        # Act
        response = self._answer(self.open_weakness, {"fix": "accept"})

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.open_weakness.refresh_from_db()
        self.assertEqual(
            self.open_weakness.inactive_reason, KeyInsightInactiveReason.RESOLVED
        )

    def test_accept_is_refused_without_a_suggestion_or_for_others(self, _md):
        # Act
        no_suggestion = self._answer(self.two, {"fix": "accept"})
        outsider = self._answer(self.one, {"fix": "accept"}, user=self.reviewer)
        mixed = self._answer(self.one, {"fix": "accept", "state": "clear"})

        # Assert
        self.assertEqual(no_suggestion.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(outsider.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(mixed.status_code, status.HTTP_400_BAD_REQUEST)

    def test_the_author_gets_counts_but_not_the_suggestions(self, _md):
        # Arrange
        self._answer(self.one, {"fix": "accept"})

        # Act
        def payload(view):
            return ProposalKeyInsightSerializer(
                self.key_insight, context={VIEW_CONTEXT_KEY: view}
            ).data

        full = payload(KeyInsightView.FULL)
        author = payload(KeyInsightView.AUTHOR)
        public = payload(KeyInsightView.PUBLIC)

        # Assert
        self.assertEqual(
            full["weakness_counts"], {"resolved": 1, "open": 2, "fix_suggested": 1}
        )
        self.assertEqual(author["weakness_counts"], {"resolved": 1, "open": 2})
        self.assertNotIn("weakness_counts", public)
        suggested = next(i for i in full["items"] if i["id"] == self.open_weakness.id)
        self.assertIn(QUOTE, suggested["fix_note"])
        for row in author["items"] + author["inactive_items"]:
            self.assertNotIn("fix_note", row)
            self.assertNotIn("fix_suggested_at", row)
