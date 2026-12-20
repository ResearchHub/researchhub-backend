from unittest import TestCase as PlainTestCase

from django.test import TestCase
from django.utils import timezone

from ai_peer_review.models import (
    KeyInsightCheck,
    KeyInsightInactiveReason,
    KeyInsightItemState,
    KeyInsightItemType,
    KeyInsightVerdict,
    ProposalKeyInsight,
    ProposalKeyInsightItem,
    ProposalReview,
    Status,
)
from ai_peer_review.services.key_insight_points import (
    MAX_ACTIVE_PER_TYPE,
    RunOutput,
    apply_run_output,
    current_points_prompt_text,
    match_section,
    parse_facts,
    parse_run_output,
    proposal_headings,
)
from researchhub_comment.constants.rh_comment_thread_types import COMMUNITY_REVIEW
from researchhub_comment.models import RhCommentModel, RhCommentThreadModel
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import PREREGISTRATION
from user.tests.helpers import create_random_authenticated_user

PROPOSAL = """# Saliva test for sepsis

## 1. Background
Text.

## 2. Methods and Design
Text.

**Budget**
Text.
"""


class ParseTests(PlainTestCase):
    def test_headings_include_markdown_and_bold_lines(self):
        # Act
        headings = proposal_headings(PROPOSAL)

        # Assert
        self.assertEqual(
            headings,
            [
                "Saliva test for sepsis",
                "1. Background",
                "2. Methods and Design",
                "Budget",
            ],
        )

    def test_headings_from_the_editor_html(self):
        # Arrange: proposals published from the editor are stored as HTML
        body = (
            '<h1>Saliva test</h1><p>Intro</p><h2 class="x">2. <strong>Methods'
            "</strong> &amp; Design</h2><p>Text</p>"
        )

        # Act
        headings = proposal_headings(body)

        # Assert
        self.assertEqual(headings, ["Saliva test", "2. Methods & Design"])
        self.assertEqual(match_section("Methods", headings), "Methods")

    def test_section_is_kept_only_when_it_matches_a_heading(self):
        # Arrange
        headings = proposal_headings(PROPOSAL)

        # Act / Assert
        self.assertEqual(match_section("Methods", headings), "Methods")
        self.assertEqual(match_section("budget", headings), "budget")
        self.assertIsNone(match_section("Aims", headings))
        self.assertIsNone(match_section("Method", headings))
        self.assertIsNone(match_section(None, headings))

    def test_facts_are_runs_and_tests_only_and_short(self):
        # Act
        facts = parse_facts(
            [
                {"label": "tests", "value": "Saliva test for sepsis"},
                {"label": "Runs", "value": "18 months"},
                {"label": "Team", "value": "2 labs"},
                {"label": "Asks", "value": "$50,000"},
                {"label": "Runs", "value": "2 years"},
                {"label": "Tests", "value": "x" * 25},
            ]
        )

        # Assert
        self.assertEqual(
            facts,
            [
                {"label": "Runs", "value": "18 months"},
                {"label": "Tests", "value": "Saliva test for sepsis"},
            ],
        )

    def test_run_output_reads_actions_and_falls_back_to_outdated(self):
        # Act
        output = parse_run_output(
            {
                "summary_first": "One.",
                "summary_second": "Two.",
                "current": [
                    {"id": 1, "action": "keep"},
                    {"id": 2, "action": "update", "label": "New", "section": "Aims"},
                    {
                        "id": 3,
                        "action": "retire",
                        "reason": "resolved",
                        "fix_note": ' Adds "a power calculation". ',
                    },
                    {"id": 4, "action": "retire", "reason": "made up"},
                    {"id": "5", "action": "retire"},
                    {"id": 6, "action": "update", "label": ""},
                ],
                "new_weaknesses": [{"label": "W", "section": "Methods"}, {"x": 1}],
            },
            proposal_headings(PROPOSAL),
        )

        # Assert
        self.assertEqual(output.tldr, "One. Two.")
        self.assertEqual(list(output.updates), [2])
        self.assertIsNone(output.updates[2].section)
        self.assertEqual(output.retires, {3: "resolved", 4: "outdated"})
        self.assertEqual(output.fix_notes, {3: 'Adds "a power calculation".'})
        self.assertEqual([p.label for p in output.new_weaknesses], ["W"])
        self.assertEqual(output.new_weaknesses[0].section, "Methods")

    def test_old_shape_points_are_read_as_new_points(self):
        # Act
        with self.assertLogs("ai_peer_review.services.key_insight_points", "WARNING"):
            output = parse_run_output(
                {
                    "tldr": "Old.",
                    "strengths": [{"label": "S"}],
                    "weaknesses": [{"label": "W"}],
                },
                [],
            )

        # Assert
        self.assertEqual([p.label for p in output.new_strengths], ["S"])
        self.assertEqual([p.label for p in output.new_weaknesses], ["W"])

    def test_old_shape_keys_are_ignored_in_a_new_shape_answer(self):
        # Act
        output = parse_run_output(
            {"current": [], "strengths": [{"label": "S"}], "weaknesses": []}, []
        )

        # Assert
        self.assertEqual(output.new_strengths, [])

    def test_old_shape_summary_is_kept(self):
        # Act
        output = parse_run_output({"tldr": "Old summary. Two."}, [])

        # Assert
        self.assertEqual(output.summary_first, "Old summary. Two.")
        self.assertEqual(output.tldr, "Old summary. Two.")


class ApplyRunOutputTests(TestCase):
    def setUp(self):
        self.user = create_random_authenticated_user("points_user")
        post = create_post(
            created_by=self.user, document_type=PREREGISTRATION, title="Points"
        )
        self.post = post
        review = ProposalReview.objects.create(
            unified_document=post.unified_document,
            created_by=self.user,
            status=Status.COMPLETED,
        )
        self.ki = ProposalKeyInsight.objects.create(
            proposal_review=review, status=Status.COMPLETED
        )
        self.now = timezone.now()

    def _item(self, label, item_type=KeyInsightItemType.WEAKNESS, **fields):
        return ProposalKeyInsightItem.objects.create(
            key_insight=self.ki,
            item_type=item_type,
            label=label,
            description="Old text.",
            **fields,
        )

    def _apply(self, **output):
        apply_run_output(self.ki, RunOutput(**output), self.now)

    def _apply_update(self, **output):
        apply_run_output(self.ki, RunOutput(**output), self.now, new_in_update=True)

    def _text(self, label):
        parsed = parse_run_output({"new_weaknesses": [{"label": label}]}, [])
        return parsed.new_weaknesses[0]

    def test_open_point_is_reworded_in_place(self):
        # Arrange
        item = self._item("Old")

        # Act
        self._apply(updates={item.id: self._text("New")})

        # Assert
        item.refresh_from_db()
        self.assertEqual(item.label, "New")
        self.assertEqual(ProposalKeyInsightItem.objects.count(), 1)

    def test_point_a_person_acted_on_is_never_reworded(self):
        # Arrange
        item = self._item("Old", state=KeyInsightItemState.CONFIRMED)

        # Act
        self._apply(updates={item.id: self._text("New")})

        # Assert
        item.refresh_from_db()
        self.assertEqual(item.label, "Old")

    def test_point_with_reviewer_answers_is_never_reworded(self):
        # Arrange
        item = self._item("Old")
        thread = RhCommentThreadModel.objects.create(
            content_object=self.post, created_by=self.user, updated_by=self.user
        )
        comment = RhCommentModel.objects.create(
            comment_content_json={"ops": [{"insert": "Review"}]},
            thread=thread,
            created_by=self.user,
            updated_by=self.user,
            comment_type=COMMUNITY_REVIEW,
        )
        KeyInsightCheck.objects.create(
            item=item, comment=comment, user=self.user, verdict=KeyInsightVerdict.AGREE
        )

        # Act
        self._apply(updates={item.id: self._text("New")})

        # Assert
        item.refresh_from_db()
        self.assertEqual(item.label, "Old")

    def test_open_point_is_retired_not_deleted(self):
        # Arrange
        item = self._item("Old")

        # Act
        self._apply(retires={item.id: KeyInsightInactiveReason.RESOLVED})

        # Assert
        item.refresh_from_db()
        self.assertEqual(item.inactive_reason, KeyInsightInactiveReason.RESOLVED)
        self.assertEqual(item.inactive_at, self.now)
        self.assertFalse(item.is_active)

    def test_retiring_a_checked_point_only_suggests_a_fix(self):
        # Arrange
        item = self._item("Old", state=KeyInsightItemState.IN_REVIEW)

        # Act
        self._apply(retires={item.id: KeyInsightInactiveReason.RESOLVED})

        # Assert
        item.refresh_from_db()
        self.assertTrue(item.is_active)
        self.assertEqual(item.inactive_reason, "")
        self.assertEqual(item.fix_suggested_at, self.now)

    def test_a_suggested_fix_keeps_the_ai_evidence(self):
        # Arrange
        item = self._item("Old", state=KeyInsightItemState.NOT_CONFIRMED)
        note = 'The update adds "90% power at alpha 0.05".'

        # Act
        self._apply(
            retires={item.id: KeyInsightInactiveReason.RESOLVED},
            fix_notes={item.id: note},
        )

        # Assert
        item.refresh_from_db()
        self.assertTrue(item.is_active)
        self.assertEqual(item.fix_suggested_at, self.now)
        self.assertEqual(item.fix_note, note)

    def test_confirmed_weakness_is_resolved_with_its_quote(self):
        # Arrange
        item = self._item("Old", state=KeyInsightItemState.CONFIRMED)
        note = 'The update adds "90% power at alpha 0.05".'

        # Act
        self._apply(
            retires={item.id: KeyInsightInactiveReason.RESOLVED},
            fix_notes={item.id: note},
        )

        # Assert
        item.refresh_from_db()
        self.assertFalse(item.is_active)
        self.assertEqual(item.state, KeyInsightItemState.CONFIRMED)
        self.assertEqual(item.inactive_reason, KeyInsightInactiveReason.RESOLVED)
        self.assertEqual(item.fix_note, note)
        self.assertIsNone(item.fix_suggested_at)

    def test_fixed_point_in_review_is_resolved_and_leaves_the_bounty(self):
        # Arrange
        item = self._item("Old", state=KeyInsightItemState.IN_REVIEW)
        note = 'Methods now say "64 residents, 80% power".'

        # Act
        apply_run_output(
            self.ki,
            RunOutput(
                retires={item.id: KeyInsightInactiveReason.RESOLVED},
                fix_notes={item.id: note},
            ),
            self.now,
        )

        # Assert
        item.refresh_from_db()
        self.assertFalse(item.is_active)
        self.assertEqual(item.state, KeyInsightItemState.CLEAR)
        self.assertEqual(item.inactive_reason, KeyInsightInactiveReason.RESOLVED)
        self.assertEqual(item.fix_note, note)
        self.assertIsNone(item.fix_suggested_at)

    def test_fixed_point_waiting_for_review_is_resolved(self):
        # Arrange
        item = self._item("Old", state=KeyInsightItemState.NEEDS_REVIEW)

        # Act
        self._apply(
            retires={item.id: KeyInsightInactiveReason.RESOLVED},
            fix_notes={item.id: "Quote."},
        )

        # Assert
        item.refresh_from_db()
        self.assertFalse(item.is_active)
        self.assertEqual(item.state, KeyInsightItemState.CLEAR)

    def test_resolved_points_in_review_free_room_for_a_new_point(self):
        # Arrange: five weaknesses in review, two of them fixed by the update
        items = [
            self._item(f"Kept {i}", order=i, state=KeyInsightItemState.IN_REVIEW)
            for i in range(MAX_ACTIVE_PER_TYPE)
        ]
        fixed = items[:2]
        budget = self._text("Budget over the cap")
        budget.why = "introduced"

        # Act
        apply_run_output(
            self.ki,
            RunOutput(
                retires={i.id: KeyInsightInactiveReason.RESOLVED for i in fixed},
                fix_notes={i.id: "Quote." for i in fixed},
                new_weaknesses=[budget],
            ),
            self.now,
            new_in_update=True,
        )

        # Assert
        added = self.ki.items.get(label="Budget over the cap")
        self.assertTrue(added.new_in_update)
        active = [
            i
            for i in self.ki.items.all()
            if i.is_active and i.item_type == KeyInsightItemType.WEAKNESS
        ]
        self.assertEqual(len(active), 4)

    def test_an_update_clears_the_previous_new_marks(self):
        # Arrange
        earlier = self._item("Earlier", new_in_update=True)

        # Act
        self._apply_update(new_weaknesses=[self._text("Latest")])

        # Assert
        earlier.refresh_from_db()
        self.assertFalse(earlier.new_in_update)
        self.assertTrue(self.ki.items.get(label="Latest").new_in_update)

    def test_a_run_without_an_update_keeps_the_new_marks(self):
        # Arrange
        earlier = self._item("Earlier", new_in_update=True)

        # Act
        self._apply()

        # Assert
        earlier.refresh_from_db()
        self.assertTrue(earlier.new_in_update)

    def test_confirmed_weakness_without_a_quote_stays(self):
        # Arrange
        item = self._item("Old", state=KeyInsightItemState.CONFIRMED)

        # Act
        self._apply(retires={item.id: KeyInsightInactiveReason.RESOLVED})

        # Assert
        item.refresh_from_db()
        self.assertTrue(item.is_active)
        self.assertIsNone(item.fix_suggested_at)

    def test_not_confirmed_weakness_only_gets_a_suggestion(self):
        # Arrange
        item = self._item("Old", state=KeyInsightItemState.NOT_CONFIRMED)

        # Act
        self._apply(
            retires={item.id: KeyInsightInactiveReason.RESOLVED},
            fix_notes={item.id: "Quote."},
        )

        # Assert
        item.refresh_from_db()
        self.assertTrue(item.is_active)
        self.assertEqual(item.fix_suggested_at, self.now)

    def test_a_strength_is_never_resolved(self):
        # Arrange
        item = self._item("Old", item_type=KeyInsightItemType.STRENGTH)

        # Act
        self._apply(retires={item.id: KeyInsightInactiveReason.RESOLVED})

        # Assert
        item.refresh_from_db()
        self.assertEqual(item.inactive_reason, KeyInsightInactiveReason.OUTDATED)

    def test_removed_point_is_left_alone(self):
        # Arrange
        item = self._item("Old", state=KeyInsightItemState.REMOVED)

        # Act
        self._apply(
            updates={item.id: self._text("New")},
            retires={item.id: KeyInsightInactiveReason.OUTDATED},
        )

        # Assert
        item.refresh_from_db()
        self.assertEqual(item.label, "Old")
        self.assertEqual(item.inactive_reason, "")

    def test_new_points_fill_up_to_the_limit_after_the_last_order(self):
        # Arrange
        for i in range(MAX_ACTIVE_PER_TYPE - 2):
            self._item(f"Kept {i}", order=i)
        self._item("Retired", order=7, inactive_reason="outdated")

        # Act
        self._apply(
            new_weaknesses=[self._text(f"New {i}") for i in range(3)]
            + [self._text("kept 0")]
        )

        # Assert
        active = [i for i in self.ki.items.all() if i.is_active]
        self.assertEqual(len(active), MAX_ACTIVE_PER_TYPE)
        new = self.ki.items.filter(label__startswith="New").order_by("order")
        self.assertEqual(
            [(i.label, i.order) for i in new], [("New 0", 8), ("New 1", 9)]
        )

    def test_old_shape_answer_adds_nothing_past_the_limit(self):
        # Arrange
        for i in range(MAX_ACTIVE_PER_TYPE):
            self._item(f"Kept {i}", order=i)
        output = parse_run_output({"weaknesses": [{"label": "Another"}]}, [])

        # Act
        apply_run_output(self.ki, output, self.now)

        # Assert
        self.assertEqual(self.ki.items.count(), MAX_ACTIVE_PER_TYPE)

    def test_open_point_without_a_question_is_flagged_for_an_update(self):
        # Arrange
        old = self._item("Old style")
        new = self._item("New style", reviewer_question="Is the test named?")
        locked = self._item("Marked", state=KeyInsightItemState.NEEDS_REVIEW)

        # Act
        text = current_points_prompt_text(self.ki.items.prefetch_related("checks"))

        # Assert
        self.assertIn(f"- id {old.id}, weakness, open, needs update: Old style", text)
        self.assertIn(f"- id {new.id}, weakness, open: New style", text)
        self.assertIn(f"- id {locked.id}, weakness, locked: Marked", text)

    def test_update_fills_in_an_old_point_and_keeps_its_id(self):
        # Arrange
        old = self._item("Old style")
        output = parse_run_output(
            {
                "current": [
                    {
                        "id": old.id,
                        "action": "update",
                        "label": "Reference test is not named",
                        "description": "Name the test.",
                        "reviewer_question": "Is the reference test named?",
                    }
                ]
            },
            [],
        )

        # Act
        apply_run_output(self.ki, output, self.now)

        # Assert
        old.refresh_from_db()
        self.assertEqual(old.label, "Reference test is not named")
        self.assertEqual(old.reviewer_question, "Is the reference test named?")
        self.assertEqual(self.ki.items.count(), 1)

    def test_prompt_lists_the_section_and_question(self):
        # Arrange
        item = self._item(
            "Sample size", section="Methods", reviewer_question="Is n justified?"
        )

        # Act
        text = current_points_prompt_text(self.ki.items.prefetch_related("checks"))

        # Assert
        self.assertIn(
            f"- id {item.id}, weakness, open: Sample size - Old text."
            " | section: Methods | question: Is n justified?",
            text,
        )

    def test_retired_and_added_back_keeps_the_point_and_its_id(self):
        # Arrange
        item = self._item("Sample size is not justified")

        # Act
        self._apply(
            retires={item.id: KeyInsightInactiveReason.OUTDATED},
            new_weaknesses=[self._text("Sample size is not justified")],
        )

        # Assert
        item.refresh_from_db()
        self.assertTrue(item.is_active)
        self.assertEqual(self.ki.items.count(), 1)

    def test_a_new_point_repeating_an_active_label_is_skipped(self):
        # Arrange
        self._item("Sample size is not justified")

        # Act
        self._apply(new_weaknesses=[self._text("Sample size is not justified.")])

        # Assert
        self.assertEqual(self.ki.items.count(), 1)
