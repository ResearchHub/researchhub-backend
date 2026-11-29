from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import TestCase, override_settings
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
from ai_peer_review.serializers import ProposalReviewSerializer
from ai_peer_review.services.auto_run_guards import AutoRunGuardsService
from ai_peer_review.services.proposal_review_service import (
    proposal_input_hash,
    run_proposal_review,
)
from ai_peer_review.signals import preregistration_substantively_updated
from ai_peer_review.tasks import (
    auto_run_proposal_reviews_for_post,
    guarded_run_proposal_review,
)
from purchase.models import Grant, GrantApplication
from reputation.models import Escrow
from reputation.related_models.bounty import Bounty
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
)
from user.tests.helpers import create_random_authenticated_user

GUARDS = "ai_peer_review.services.auto_run_guards"
TEXT = "Aims. Methods. Budget."


class _ProposalFixture:
    def setUp(self):
        cache.clear()
        self.moderator = create_random_authenticated_user("rr_mod", moderator=True)
        self.author = create_random_authenticated_user("rr_author")
        grant_post = create_post(created_by=self.moderator, document_type=GRANT)
        self.grant = Grant.objects.create(
            created_by=self.moderator,
            unified_document=grant_post.unified_document,
            amount=Decimal(10000),
            description="Grant",
            status=Grant.OPEN,
        )
        self.post = create_post(
            created_by=self.author, document_type=PREREGISTRATION, title="Prop"
        )
        self.ud = self.post.unified_document
        GrantApplication.objects.create(
            grant=self.grant, preregistration_post=self.post, applicant=self.author
        )
        self.review = ProposalReview.objects.create(
            unified_document=self.ud,
            grant=self.grant,
            status=Status.COMPLETED,
            last_input_hash=proposal_input_hash(TEXT),
        )

    def tearDown(self):
        cache.clear()

    def _key_insight_item(self, state):
        ki, _ = ProposalKeyInsight.objects.get_or_create(
            proposal_review=self.review, defaults={"status": Status.COMPLETED}
        )
        return ProposalKeyInsightItem.objects.create(
            key_insight=ki,
            item_type=KeyInsightItemType.WEAKNESS,
            label="Sample size is not justified",
            state=state,
        )

    def _review_bounty(self, bounty_status):
        escrow = Escrow.objects.create(
            hold_type=Escrow.BOUNTY,
            amount_holding=Decimal(100),
            created_by=self.moderator,
            content_type=ContentType.objects.get_for_model(self.post),
            object_id=self.post.id,
        )
        return Bounty.objects.create(
            created_by=self.moderator,
            amount=Decimal(100),
            bounty_type=Bounty.Type.REVIEW,
            escrow=escrow,
            item_content_type=ContentType.objects.get_for_model(self.post),
            item_object_id=self.post.id,
            unified_document=self.ud,
            status=bounty_status,
        )


@patch(f"{GUARDS}.get_proposal_markdown", return_value=TEXT)
class ReRunGuardTests(_ProposalFixture, TestCase):
    def test_skips_when_text_unchanged(self, _md):
        # Act
        skip, reason = AutoRunGuardsService.should_skip_proposal_review(self.review)

        # Assert
        self.assertTrue(skip)
        self.assertEqual(reason, "unchanged")

    def test_runs_when_text_changed_and_no_editor_started(self, md):
        # Arrange
        md.return_value = TEXT + " New aim."

        # Act
        skip, reason = AutoRunGuardsService.should_skip_proposal_review(self.review)

        # Assert
        self.assertFalse(skip, reason)

    def test_clear_items_do_not_count_as_started(self, md):
        # Arrange
        md.return_value = TEXT + " New aim."
        self._key_insight_item(KeyInsightItemState.CLEAR)

        # Act
        skip, _ = AutoRunGuardsService.should_skip_proposal_review(self.review)

        # Assert
        self.assertFalse(skip)

    def test_skips_once_an_item_is_marked(self, md):
        # Arrange
        md.return_value = TEXT + " New aim."
        self._key_insight_item(KeyInsightItemState.REMOVED)

        # Act
        skip, reason = AutoRunGuardsService.should_skip_proposal_review(self.review)

        # Assert
        self.assertTrue(skip)
        self.assertEqual(reason, "editor_started")

    def test_skips_while_a_review_bounty_is_open(self, md):
        # Arrange
        md.return_value = TEXT + " New aim."
        self._review_bounty(Bounty.ASSESSMENT)

        # Act
        skip, reason = AutoRunGuardsService.should_skip_proposal_review(self.review)

        # Assert
        self.assertTrue(skip)
        self.assertEqual(reason, "editor_started")

    def test_closed_bounty_does_not_count_as_started(self, md):
        # Arrange
        md.return_value = TEXT + " New aim."
        self._review_bounty(Bounty.CLOSED)

        # Act
        skip, _ = AutoRunGuardsService.should_skip_proposal_review(self.review)

        # Assert
        self.assertFalse(skip)

    def test_force_ignores_hash_and_editor_start(self, _md):
        # Arrange
        self._key_insight_item(KeyInsightItemState.NEEDS_REVIEW)

        # Act
        skip, _ = AutoRunGuardsService.should_skip_proposal_review(
            self.review, force=True
        )

        # Assert
        self.assertFalse(skip)


@patch(f"{GUARDS}.get_proposal_markdown", return_value=TEXT + " New aim.")
class EditedAfterInsightsTests(_ProposalFixture, TestCase):
    @patch("ai_peer_review.tasks.run_proposal_review")
    def test_save_after_editor_started_flags_instead_of_running(self, mock_run, _md):
        # Arrange
        self._key_insight_item(KeyInsightItemState.NEEDS_REVIEW)

        # Act
        guarded_run_proposal_review(self.review.id, force=False)
        first = ProposalReview.objects.get(pk=self.review.id).proposal_edited_at
        guarded_run_proposal_review(self.review.id, force=False)

        # Assert
        mock_run.assert_not_called()
        self.review.refresh_from_db()
        self.assertIsNotNone(first)
        self.assertEqual(self.review.proposal_edited_at, first)
        self.assertEqual(self.review.status, Status.COMPLETED)
        data = ProposalReviewSerializer(self.review).data
        self.assertIsNotNone(data["proposal_edited_since"])

    @patch("ai_peer_review.tasks.run_proposal_review")
    def test_unchanged_save_does_not_flag(self, _mock_run, md):
        # Arrange
        md.return_value = TEXT
        self._key_insight_item(KeyInsightItemState.NEEDS_REVIEW)

        # Act
        guarded_run_proposal_review(self.review.id, force=False)

        # Assert
        self.review.refresh_from_db()
        self.assertIsNone(self.review.proposal_edited_at)


class SaveDebounceTests(_ProposalFixture, TestCase):
    @override_settings(AI_REVIEW_SAVE_DELAY_SECONDS=900)
    @patch("ai_peer_review.tasks.auto_run_proposal_reviews_for_post.apply_async")
    def test_save_schedules_run_after_delay(self, mock_async):
        # Act
        with self.captureOnCommitCallbacks(execute=True):
            preregistration_substantively_updated.send(
                sender=None, post_id=self.post.id
            )

        # Assert
        mock_async.assert_called_once()
        kwargs = mock_async.call_args.kwargs
        self.assertEqual(kwargs["countdown"], 900)
        self.assertEqual(kwargs["args"], [self.post.id])
        self.assertFalse(kwargs["kwargs"]["force"])
        self.assertTrue(kwargs["kwargs"]["save_token"])

    @patch("ai_peer_review.tasks.guarded_run_proposal_review.delay")
    def test_only_the_last_save_runs(self, mock_guarded):
        # Arrange
        first = AutoRunGuardsService.new_save_token(self.post.id)
        last = AutoRunGuardsService.new_save_token(self.post.id)

        # Act
        auto_run_proposal_reviews_for_post(self.post.id, save_token=first)
        auto_run_proposal_reviews_for_post(self.post.id, save_token=last)

        # Assert
        mock_guarded.assert_called_once_with(self.review.id, False)


@patch("ai_peer_review.services.proposal_review_service.FundingCacheMixin")
@patch("ai_peer_review.services.proposal_review_service.upsert_proposal_review_comment")
@patch("ai_peer_review.services.proposal_review_service.recompute_overall_fields")
@patch(
    "ai_peer_review.services.proposal_review_service."
    "normalize_category_scores_from_item_decisions"
)
@patch(
    "ai_peer_review.services.proposal_review_service.parse_json_response",
    return_value={"overall_rating": "good", "overall_score_numeric": 4},
)
@patch("ai_peer_review.services.proposal_review_service.BedrockLLMService")
@patch(
    "ai_peer_review.services.proposal_review_service.fetch_proposal_review_web_context",
    return_value="",
)
@patch(
    "ai_peer_review.services.proposal_review_service.build_author_context_snippet",
    return_value="",
)
@patch(
    "ai_peer_review.services.proposal_review_service.build_researcher_external_context",
    return_value="",
)
@patch(
    "ai_peer_review.services.proposal_review_service.get_proposal_markdown",
    return_value=TEXT + " New aim.",
)
class RunStoresInputHashTests(_ProposalFixture, TestCase):
    def test_completed_run_stores_hash_and_clears_flag(self, *mocks):
        # Arrange
        bedrock = mocks[4]
        bedrock.return_value = MagicMock(model_id="m")
        self.review.status = Status.PENDING
        self.review.proposal_edited_at = "2026-11-29T10:00:00Z"
        self.review.save()

        # Act
        run_proposal_review(self.review.id)

        # Assert
        self.review.refresh_from_db()
        self.assertEqual(self.review.status, Status.COMPLETED)
        self.assertEqual(
            self.review.last_input_hash, proposal_input_hash(TEXT + " New aim.")
        )
        self.assertIsNone(self.review.proposal_edited_at)


class ForceReRunViewTests(_ProposalFixture, APITestCase):
    url = "/api/ai_peer_review/proposal-review/"

    def _post(self, **extra):
        self.client.force_authenticate(self.moderator)
        return self.client.post(
            self.url,
            {"unified_document_id": self.ud.id, "grant_id": self.grant.id, **extra},
            format="json",
        )

    @patch("ai_peer_review.views.proposal_review_views.process_proposal_review_task")
    def test_force_reruns_completed_review(self, mock_task):
        # Act
        r = self._post(force=True)

        # Assert
        self.assertEqual(r.status_code, status.HTTP_202_ACCEPTED)
        mock_task.delay.assert_called_once_with(self.review.id)
        self.review.refresh_from_db()
        self.assertEqual(self.review.status, Status.PENDING)

    @patch("ai_peer_review.views.proposal_review_views.process_proposal_review_task")
    def test_without_force_completed_review_is_returned(self, mock_task):
        # Act
        r = self._post()

        # Assert
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertTrue(r.data["already_exists"])
        mock_task.delay.assert_not_called()

    def test_force_needs_editor_or_moderator(self):
        # Arrange
        self.client.force_authenticate(self.author)

        # Act
        r = self.client.post(
            self.url,
            {"unified_document_id": self.ud.id, "grant_id": self.grant.id, "force": 1},
            format="json",
        )

        # Assert
        self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN)
