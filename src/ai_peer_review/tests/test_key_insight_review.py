import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import TestCase as UnitTestCase
from unittest.mock import MagicMock, patch

from django.contrib.contenttypes.models import ContentType
from rest_framework.test import APITestCase

from ai_peer_review.models import (
    KeyInsightCheck,
    KeyInsightItemState,
    KeyInsightItemType,
    ProposalKeyInsight,
    ProposalKeyInsightItem,
    ProposalReview,
    Status,
)
from ai_peer_review.serializers import ProposalReviewSerializer
from ai_peer_review.services.key_insight_check_summary_service import (
    KeyInsightCheckSummaryService,
)
from ai_peer_review.services.key_insight_review_service import suggested_outcome
from ai_peer_review.services.proposal_review_comment_service import (
    upsert_proposal_review_comment,
)
from ai_peer_review.tasks import summarize_awarded_key_insight_checks
from reputation.distributions import Distribution as Dist
from reputation.distributor import Distributor
from reputation.models import Bounty, BountyFee, BountySolution
from researchhub_comment.models import RhCommentModel
from researchhub_comment.tests.helpers import create_rh_comment
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import PREREGISTRATION
from review.models import Review
from user.related_models.user_model import AI_EXPERT_EMAIL, FOUNDATION_EMAIL, User
from user.tests.helpers import (
    create_hub_editor,
    create_random_authenticated_user,
    create_user,
)

ITEM_URL = "/api/ai_peer_review/key-insight-items/{}/"
CHECKS_URL = "/api/ai_peer_review/key-insight-checks/"


class SuggestedOutcomeTests(UnitTestCase):
    def _checks(self, *verdicts):
        return [SimpleNamespace(verdict=v) for v in verdicts]

    def test_no_checks(self):
        self.assertIsNone(suggested_outcome([]))

    def test_agree_and_partly_confirm(self):
        self.assertEqual(
            suggested_outcome(self._checks("agree", "partly")), "confirmed"
        )

    def test_all_disagree(self):
        self.assertEqual(
            suggested_outcome(self._checks("disagree", "disagree")), "not_confirmed"
        )

    def test_mixed_is_split(self):
        self.assertEqual(suggested_outcome(self._checks("agree", "disagree")), "split")


class _KeyInsightFixture:
    """A proposal in a hub with an AI review and three key insights."""

    def _set_up_proposal(self):
        self.owner = create_random_authenticated_user("ki_flow_owner")
        self.editor, self.hub = create_hub_editor("ki_flow_editor", "KI Flow Hub")
        self.other_editor, _ = create_hub_editor("ki_flow_other", "KI Other Hub")
        self.moderator = create_random_authenticated_user("ki_flow_mod", moderator=True)
        self.post = create_post(
            created_by=self.owner, document_type=PREREGISTRATION, title="KI flow"
        )
        self.ud = self.post.unified_document
        self.ud.hubs.add(self.hub)
        self.review = ProposalReview.objects.create(
            created_by=self.moderator,
            unified_document=self.ud,
            status=Status.COMPLETED,
            overall_score_numeric=3,
            result_data={"overall_summary": "Fine."},
        )
        self.ki = ProposalKeyInsight.objects.create(
            proposal_review=self.review, status=Status.COMPLETED, tldr="TLDR."
        )
        self.strength = self._item(KeyInsightItemType.STRENGTH, "Clear aims", 0)
        self.weak_a = self._item(KeyInsightItemType.WEAKNESS, "Test not named", 0)
        self.weak_b = self._item(KeyInsightItemType.WEAKNESS, "Small sample", 1)

    def _item(self, item_type, label, order, state=KeyInsightItemState.CLEAR):
        return ProposalKeyInsightItem.objects.create(
            key_insight=self.ki,
            item_type=item_type,
            label=label,
            description=f"{label}.",
            order=order,
            state=state,
        )


class KeyInsightSerializerTests(_KeyInsightFixture, APITestCase):
    def setUp(self):
        self._set_up_proposal()

    def test_item_has_contract_fields(self):
        # Act
        data = ProposalReviewSerializer(self.review).data

        # Assert
        item = data["key_insight"]["items"][0]
        for field in (
            "id",
            "item_type",
            "label",
            "description",
            "section",
            "order",
            "state",
            "source",
            "source_comment_id",
            "reviewer_question",
            "bounty_id",
            "checks",
            "suggested_outcome",
            "decided_by_id",
            "decided_at",
        ):
            self.assertIn(field, item)
        self.assertEqual(item["state"], "clear")
        self.assertEqual(item["source"], "ai")
        self.assertEqual(item["checks"], [])
        self.assertIsNone(item["suggested_outcome"])

    def test_removed_items_hidden_from_readers(self):
        # Arrange
        self.weak_b.state = KeyInsightItemState.REMOVED
        self.weak_b.save()
        request = SimpleNamespace(user=self.owner)

        # Act
        data = ProposalReviewSerializer(self.review, context={"request": request}).data

        # Assert
        ids = [i["id"] for i in data["key_insight"]["items"]]
        self.assertNotIn(self.weak_b.id, ids)
        self.assertEqual(len(ids), 2)

    def test_removed_items_shown_to_editors(self):
        # Arrange
        self.weak_b.state = KeyInsightItemState.REMOVED
        self.weak_b.save()
        request = SimpleNamespace(user=self.editor)

        # Act
        data = ProposalReviewSerializer(self.review, context={"request": request}).data

        # Assert
        ids = [i["id"] for i in data["key_insight"]["items"]]
        self.assertIn(self.weak_b.id, ids)

    def test_public_post_payload_hides_removed_items(self):
        # Arrange
        self.weak_b.state = KeyInsightItemState.REMOVED
        self.weak_b.save()

        # Act
        data = ProposalReviewSerializer(self.review, context={}).data

        # Assert
        ids = [i["id"] for i in data["key_insight"]["items"]]
        self.assertNotIn(self.weak_b.id, ids)


class KeyInsightItemPatchTests(_KeyInsightFixture, APITestCase):
    def setUp(self):
        self._set_up_proposal()

    def _patch(self, user, item, body):
        if user is not None:
            self.client.force_authenticate(user)
        return self.client.patch(ITEM_URL.format(item.id), body, format="json")

    def test_hub_editor_marks_needs_review_with_question(self):
        # Act
        r = self._patch(
            self.editor,
            self.weak_a,
            {"state": "needs_review", "reviewer_question": "Is it named?"},
        )

        # Assert
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["state"], "needs_review")
        self.weak_a.refresh_from_db()
        self.assertEqual(self.weak_a.state, KeyInsightItemState.NEEDS_REVIEW)
        self.assertEqual(self.weak_a.reviewer_question, "Is it named?")

    def test_moderator_can_remove(self):
        # Act
        r = self._patch(self.moderator, self.weak_b, {"state": "removed"})

        # Assert
        self.assertEqual(r.status_code, 200)
        self.weak_b.refresh_from_db()
        self.assertEqual(self.weak_b.state, KeyInsightItemState.REMOVED)

    def test_editor_of_other_hub_is_forbidden(self):
        # Act
        r = self._patch(self.other_editor, self.weak_a, {"state": "needs_review"})

        # Assert
        self.assertEqual(r.status_code, 403)
        self.weak_a.refresh_from_db()
        self.assertEqual(self.weak_a.state, KeyInsightItemState.CLEAR)

    def test_regular_user_and_anonymous_are_refused(self):
        # Act
        anon = self._patch(None, self.weak_a, {"state": "needs_review"})
        user = self._patch(self.owner, self.weak_a, {"state": "needs_review"})

        # Assert
        self.assertIn(anon.status_code, (401, 403))
        self.assertEqual(user.status_code, 403)

    def test_cannot_set_review_states(self):
        # Act
        r = self._patch(self.editor, self.weak_a, {"state": "confirmed"})

        # Assert
        self.assertEqual(r.status_code, 400)

    def test_refused_once_in_review_or_decided(self):
        for state in (
            KeyInsightItemState.IN_REVIEW,
            KeyInsightItemState.CONFIRMED,
            KeyInsightItemState.NOT_CONFIRMED,
        ):
            with self.subTest(state=state):
                # Arrange
                self.weak_a.state = state
                self.weak_a.save()

                # Act
                r = self._patch(self.editor, self.weak_a, {"state": "clear"})

                # Assert
                self.assertEqual(r.status_code, 400)
                self.weak_a.refresh_from_db()
                self.assertEqual(self.weak_a.state, state)

    def test_missing_item_is_404(self):
        # Arrange
        self.client.force_authenticate(self.editor)

        # Act
        r = self.client.patch(ITEM_URL.format(999999), {"state": "clear"})

        # Assert
        self.assertEqual(r.status_code, 404)


class _BountyFixture(_KeyInsightFixture):
    """Foundation account with RSC, the proposal fixture and two reviewers."""

    def setUp(self):
        create_user(email="bank@researchhub.com")
        User.objects.create(
            email=AI_EXPERT_EMAIL,
            first_name="AI",
            last_name="Expert",
            is_official_account=True,
        )
        self.foundation = create_user(email=FOUNDATION_EMAIL)
        BountyFee.objects.create(rh_pct=0.07, dao_pct=0.02)
        Distributor(
            Dist("REWARD", 1000000, give_rep=False),
            self.foundation,
            self.foundation,
            time.time(),
            self.foundation,
        ).distribute()
        self._set_up_proposal()
        self.reviewer = create_random_authenticated_user("ki_flow_reviewer")
        self.second_reviewer = create_random_authenticated_user("ki_flow_reviewer2")

    def _create_bounty(self, item_ids):
        self.client.force_authenticate(self.foundation)
        return self.client.post(
            f"/api/researchhubpost/{self.post.id}/comments/create_comment_with_bounty/",
            {
                "comment_content_json": {"ops": [{"insert": "Review please."}]},
                "amount": 150,
                "bounty_type": "REVIEW",
                "key_insight_item_ids": item_ids,
            },
            format="json",
        )

    def _bounty_in_assessment(self, item_ids):
        r = self._create_bounty(item_ids)
        self.assertEqual(r.status_code, 201, r.data)
        bounty = Bounty.objects.get(item_object_id=r.data["id"])
        bounty.status = Bounty.ASSESSMENT
        bounty.assessment_end_date = datetime.now(UTC) + timedelta(days=5)
        bounty.save()
        return bounty

    def _review_comment(self, user):
        return create_rh_comment(post=self.post, created_by=user, text="My review")

    def _post_checks(self, user, comment, checks):
        self.client.force_authenticate(user)
        return self.client.post(
            CHECKS_URL, {"comment_id": comment.id, "checks": checks}, format="json"
        )

    def _approve(self, bounty, comment, outcomes=None, legacy=False):
        self.client.force_authenticate(self.foundation)
        solutions = [
            {
                "amount": "150",
                "object_id": comment.id,
                "content_type": comment._meta.model_name,
            }
        ]
        body = (
            solutions
            if legacy
            else {"solutions": solutions, "key_insight_outcomes": outcomes or []}
        )
        return self.client.post(
            f"/api/bounty/{bounty.id}/approve_bounty/", body, format="json"
        )


class KeyInsightBountyFlowTests(_BountyFixture, APITestCase):
    """Mark, create a review bounty, submit checks, award with outcomes."""

    def test_bounty_create_links_items_in_review(self):
        # Act
        r = self._create_bounty([self.weak_a.id, self.weak_b.id])

        # Assert
        self.assertEqual(r.status_code, 201, r.data)
        bounty = Bounty.objects.get(item_object_id=r.data["id"])
        for item in (self.weak_a, self.weak_b):
            item.refresh_from_db()
            self.assertEqual(item.state, KeyInsightItemState.IN_REVIEW)
            self.assertEqual(item.bounty_id, bounty.id)
        self.strength.refresh_from_db()
        self.assertEqual(self.strength.state, KeyInsightItemState.CLEAR)

    def test_bounty_create_with_bad_item_rolls_back(self):
        # Arrange
        self.weak_b.state = KeyInsightItemState.REMOVED
        self.weak_b.save()
        bounties_before = Bounty.objects.count()

        # Act
        r = self._create_bounty([self.weak_a.id, self.weak_b.id])

        # Assert
        self.assertEqual(r.status_code, 400)
        self.assertEqual(Bounty.objects.count(), bounties_before)
        self.weak_a.refresh_from_db()
        self.assertEqual(self.weak_a.state, KeyInsightItemState.CLEAR)

    def test_bounty_create_refuses_item_of_other_document(self):
        # Arrange
        other_post = create_post(
            created_by=self.owner, document_type=PREREGISTRATION, title="Other"
        )
        other_review = ProposalReview.objects.create(
            created_by=self.moderator,
            unified_document=other_post.unified_document,
            status=Status.COMPLETED,
        )
        other_ki = ProposalKeyInsight.objects.create(proposal_review=other_review)
        other_item = ProposalKeyInsightItem.objects.create(
            key_insight=other_ki, item_type=KeyInsightItemType.WEAKNESS, label="X"
        )

        # Act
        r = self._create_bounty([other_item.id])

        # Assert
        self.assertEqual(r.status_code, 400)

    def test_bounty_without_items_works_as_before(self):
        # Act
        r = self._create_bounty(None)

        # Assert
        self.assertEqual(r.status_code, 201, r.data)
        self.assertFalse(ProposalKeyInsightItem.objects.filter(bounty__isnull=False))

    def test_checks_saved_by_review_author_and_replaced(self):
        # Arrange
        self._bounty_in_assessment([self.weak_a.id])
        comment = self._review_comment(self.reviewer)

        # Act
        first = self._post_checks(
            self.reviewer,
            comment,
            [{"item_id": self.weak_a.id, "verdict": "agree", "note": "Yes."}],
        )
        second = self._post_checks(
            self.reviewer,
            comment,
            [{"item_id": self.weak_a.id, "verdict": "partly", "note": "Mostly."}],
        )

        # Assert
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(second.status_code, 201, second.data)
        check = KeyInsightCheck.objects.get(item=self.weak_a, comment=comment)
        self.assertEqual(check.verdict, "partly")
        self.assertEqual(check.note, "Mostly.")
        self.assertEqual(check.user_id, self.reviewer.id)

    def test_checks_refused_for_someone_elses_comment(self):
        # Arrange
        self._bounty_in_assessment([self.weak_a.id])
        comment = self._review_comment(self.reviewer)

        # Act
        r = self._post_checks(
            self.second_reviewer,
            comment,
            [{"item_id": self.weak_a.id, "verdict": "agree"}],
        )

        # Assert
        self.assertEqual(r.status_code, 403)

    def test_checks_refused_for_item_not_in_review(self):
        # Arrange
        self._bounty_in_assessment([self.weak_a.id])
        comment = self._review_comment(self.reviewer)

        # Act
        r = self._post_checks(
            self.reviewer,
            comment,
            [{"item_id": self.weak_b.id, "verdict": "agree"}],
        )

        # Assert
        self.assertEqual(r.status_code, 400)
        self.assertFalse(KeyInsightCheck.objects.exists())

    def test_checks_refused_for_bad_verdict(self):
        # Arrange
        self._bounty_in_assessment([self.weak_a.id])
        comment = self._review_comment(self.reviewer)

        # Act
        r = self._post_checks(
            self.reviewer,
            comment,
            [{"item_id": self.weak_a.id, "verdict": "maybe"}],
        )

        # Assert
        self.assertEqual(r.status_code, 400)

    def test_checks_refused_for_comment_on_other_document(self):
        # Arrange
        self._bounty_in_assessment([self.weak_a.id])
        other_post = create_post(
            created_by=self.owner, document_type=PREREGISTRATION, title="Other"
        )
        comment = create_rh_comment(post=other_post, created_by=self.reviewer)

        # Act
        r = self._post_checks(
            self.reviewer,
            comment,
            [{"item_id": self.weak_a.id, "verdict": "agree"}],
        )

        # Assert
        self.assertEqual(r.status_code, 400)

    def test_serializer_shows_checks_and_suggestion(self):
        # Arrange
        self._bounty_in_assessment([self.weak_a.id])
        comment = self._review_comment(self.reviewer)
        self._post_checks(
            self.reviewer,
            comment,
            [{"item_id": self.weak_a.id, "verdict": "disagree", "note": "No."}],
        )

        # Act
        data = ProposalReviewSerializer(self.review).data

        # Assert
        item = next(
            i for i in data["key_insight"]["items"] if i["id"] == self.weak_a.id
        )
        self.assertEqual(
            [
                {k: c[k] for k in ("comment_id", "user_id", "verdict", "note")}
                for c in item["checks"]
            ],
            [
                {
                    "comment_id": comment.id,
                    "user_id": self.reviewer.id,
                    "verdict": "disagree",
                    "note": "No.",
                }
            ],
        )
        self.assertEqual(item["suggested_outcome"], "not_confirmed")

    @patch(
        "feed.views.funding_cache_mixin.FundingCacheMixin.invalidate_funding_feed_cache"
    )
    def test_award_sets_outcomes_and_assesses_ai_review(self, _mock_invalidate):
        # Arrange
        ai_comment = upsert_proposal_review_comment(self.review)
        ai_row = Review.objects.get(
            content_type=ContentType.objects.get_for_model(RhCommentModel),
            object_id=ai_comment.id,
        )
        ai_row.is_assessed = False
        ai_row.save()
        bounty = self._bounty_in_assessment([self.weak_a.id, self.weak_b.id])
        comment = self._review_comment(self.reviewer)

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            r = self._approve(
                bounty,
                comment,
                [
                    {"item_id": self.weak_a.id, "outcome": "confirmed"},
                    {"item_id": self.weak_b.id, "outcome": "not_confirmed"},
                ],
            )

        # Assert
        self.assertEqual(r.status_code, 200, r.data)
        self.weak_a.refresh_from_db()
        self.weak_b.refresh_from_db()
        self.assertEqual(self.weak_a.state, KeyInsightItemState.CONFIRMED)
        self.assertEqual(self.weak_b.state, KeyInsightItemState.NOT_CONFIRMED)
        self.assertEqual(self.weak_a.decided_by_id, self.foundation.id)
        self.assertIsNotNone(self.weak_a.decided_at)
        ai_row.refresh_from_db()
        self.assertTrue(ai_row.is_assessed)

    def test_award_still_open_keeps_ai_review_unassessed(self):
        # Arrange
        ai_comment = upsert_proposal_review_comment(self.review)
        ai_row = Review.objects.get(object_id=ai_comment.id)
        ai_row.is_assessed = False
        ai_row.save()
        bounty = self._bounty_in_assessment([self.weak_a.id, self.weak_b.id])
        comment = self._review_comment(self.reviewer)

        # Act
        r = self._approve(
            bounty,
            comment,
            [
                {"item_id": self.weak_a.id, "outcome": "confirmed"},
                {"item_id": self.weak_b.id, "outcome": "still_open"},
            ],
        )

        # Assert
        self.assertEqual(r.status_code, 200, r.data)
        self.weak_b.refresh_from_db()
        self.assertEqual(self.weak_b.state, KeyInsightItemState.NEEDS_REVIEW)
        self.assertIsNone(self.weak_b.decided_by_id)
        ai_row.refresh_from_db()
        self.assertFalse(ai_row.is_assessed)

    def test_award_with_bad_outcome_pays_nothing(self):
        # Arrange
        bounty = self._bounty_in_assessment([self.weak_a.id])
        comment = self._review_comment(self.reviewer)

        # Act
        bad_item = self._approve(
            bounty, comment, [{"item_id": self.strength.id, "outcome": "confirmed"}]
        )
        bad_value = self._approve(
            bounty, comment, [{"item_id": self.weak_a.id, "outcome": "maybe"}]
        )

        # Assert
        self.assertEqual(bad_item.status_code, 400)
        self.assertEqual(bad_value.status_code, 400)
        self.assertFalse(
            BountySolution.objects.filter(
                bounty=bounty, status=BountySolution.Status.AWARDED
            ).exists()
        )
        self.weak_a.refresh_from_db()
        self.assertEqual(self.weak_a.state, KeyInsightItemState.IN_REVIEW)

    def test_award_with_list_body_still_works(self):
        # Arrange
        bounty = self._bounty_in_assessment([self.weak_a.id])
        comment = self._review_comment(self.reviewer)

        # Act
        r = self._approve(bounty, comment, legacy=True)

        # Assert
        self.assertEqual(r.status_code, 200, r.data)
        self.weak_a.refresh_from_db()
        self.assertEqual(self.weak_a.state, KeyInsightItemState.IN_REVIEW)


class KeyInsightCheckUserAndFactsTests(_BountyFixture, APITestCase):
    def test_checks_carry_reviewer_name_and_photo(self):
        # Arrange
        self._bounty_in_assessment([self.weak_a.id])
        comment = self._review_comment(self.reviewer)
        self._post_checks(
            self.reviewer,
            comment,
            [{"item_id": self.weak_a.id, "verdict": "agree", "note": "Yes."}],
        )

        # Act
        data = ProposalReviewSerializer(self.review).data

        # Assert
        item = next(
            i for i in data["key_insight"]["items"] if i["id"] == self.weak_a.id
        )
        user = item["checks"][0]["user"]
        self.assertEqual(user["id"], self.reviewer.id)
        self.assertEqual(user["author_id"], self.reviewer.author_profile.id)
        self.assertTrue(user["name"])
        self.assertIn("profile_image", user)

    def test_key_insight_serializes_facts(self):
        # Arrange
        self.ki.facts = [{"label": "Runs", "value": "18 months"}]
        self.ki.save()

        # Act
        data = ProposalReviewSerializer(self.review).data

        # Assert
        self.assertEqual(
            data["key_insight"]["facts"], [{"label": "Runs", "value": "18 months"}]
        )


class KeyInsightCheckSummaryTests(_BountyFixture, APITestCase):
    """After an award, the AI summarizes each awarded reviewer's answer."""

    def setUp(self):
        super().setUp()
        self.bounty = self._bounty_in_assessment([self.weak_a.id, self.weak_b.id])
        self.awarded = self._review_comment(self.reviewer)
        self.not_awarded = self._review_comment(self.second_reviewer)
        self._post_checks(
            self.reviewer,
            self.awarded,
            [
                {"item_id": self.weak_a.id, "verdict": "agree", "note": "No test."},
                {"item_id": self.weak_b.id, "verdict": "disagree", "note": ""},
            ],
        )
        self._post_checks(
            self.second_reviewer,
            self.not_awarded,
            [{"item_id": self.weak_a.id, "verdict": "partly", "note": "Maybe."}],
        )

    def _award(self):
        with (
            patch(
                "ai_peer_review.tasks.summarize_awarded_key_insight_checks.delay"
            ) as mock_delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            r = self._approve(
                self.bounty,
                self.awarded,
                [{"item_id": self.weak_a.id, "outcome": "confirmed"}],
            )
        self.assertEqual(r.status_code, 200, r.data)
        return mock_delay

    @staticmethod
    def _llm(text="The proposal names no reference test.\n"):
        llm = MagicMock()
        llm.invoke.return_value = text
        return llm

    def _check(self, comment, item):
        return KeyInsightCheck.objects.get(comment=comment, item=item)

    def test_award_queues_summaries_after_commit(self):
        # Act
        mock_delay = self._award()

        # Assert
        mock_delay.assert_called_once_with(self.bounty.id)

    def test_writes_summaries_only_for_awarded_answers_with_a_note(self):
        # Arrange
        self._award()
        llm = self._llm()

        # Act
        written = KeyInsightCheckSummaryService(llm).summarize_for_bounty(
            self.bounty.id
        )

        # Assert
        self.assertEqual(written, 1)
        self.assertEqual(
            self._check(self.awarded, self.weak_a).summary,
            "The proposal names no reference test.",
        )
        self.assertIsNone(self._check(self.awarded, self.weak_b).summary)
        self.assertIsNone(self._check(self.not_awarded, self.weak_a).summary)
        user_prompt = llm.invoke.call_args.args[1]
        self.assertIn("Test not named", user_prompt)
        self.assertIn("VERDICT: agree", user_prompt)
        self.assertIn("No test.", user_prompt)

    def test_summary_is_exposed_on_checks(self):
        # Arrange
        self._award()
        KeyInsightCheckSummaryService(self._llm()).summarize_for_bounty(self.bounty.id)

        # Act
        data = ProposalReviewSerializer(self.review).data

        # Assert
        item = next(
            i for i in data["key_insight"]["items"] if i["id"] == self.weak_a.id
        )
        by_comment = {c["comment_id"]: c["summary"] for c in item["checks"]}
        self.assertEqual(
            by_comment[self.awarded.id], "The proposal names no reference test."
        )
        self.assertIsNone(by_comment[self.not_awarded.id])

    def test_running_again_keeps_existing_summaries(self):
        # Arrange
        self._award()
        llm = self._llm()
        KeyInsightCheckSummaryService(llm).summarize_for_bounty(self.bounty.id)

        # Act
        written = KeyInsightCheckSummaryService(llm).summarize_for_bounty(
            self.bounty.id
        )

        # Assert
        self.assertEqual(written, 0)
        self.assertEqual(llm.invoke.call_count, 1)

    def test_llm_error_leaves_summary_empty(self):
        # Arrange
        self._award()
        llm = MagicMock()
        llm.invoke.side_effect = RuntimeError("bedrock down")

        # Act
        written = KeyInsightCheckSummaryService(llm).summarize_for_bounty(
            self.bounty.id
        )

        # Assert
        self.assertEqual(written, 0)
        self.assertIsNone(self._check(self.awarded, self.weak_a).summary)

    @patch(
        "ai_peer_review.tasks.KeyInsightCheckSummaryService.summarize_for_bounty",
        side_effect=RuntimeError("boom"),
    )
    def test_task_only_logs_failures(self, _mock_summarize):
        # Act / Assert: no exception escapes the task
        summarize_awarded_key_insight_checks(self.bounty.id)

    def test_long_multi_paragraph_note_is_kept(self):
        # Arrange
        note = ("First paragraph. " * 300).strip() + "\n\n" + "Second paragraph."

        # Act
        r = self._post_checks(
            self.reviewer,
            self.awarded,
            [{"item_id": self.weak_a.id, "verdict": "agree", "note": note}],
        )

        # Assert
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(self._check(self.awarded, self.weak_a).note, note)
