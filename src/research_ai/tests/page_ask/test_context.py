from datetime import UTC, datetime, timedelta

from django.contrib.contenttypes.models import ContentType
from django.test import TestCase, override_settings

from ai_peer_review.models import (
    KeyInsightItemType,
    ProposalKeyInsight,
    ProposalKeyInsightItem,
    ProposalReview,
    Status,
)
from purchase.models import Fundraise, Grant
from purchase.related_models.grant_application_model import GrantApplication
from research_ai.services.page_ask import availability
from research_ai.services.page_ask.context import PageContextBuilder
from researchhub_comment.constants.rh_comment_thread_types import (
    AUTHOR_UPDATE,
    COMMUNITY_REVIEW,
    GENERIC_COMMENT,
)
from researchhub_comment.models import RhCommentModel, RhCommentThreadModel
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
)
from review.models import Review
from user.models import User
from user.related_models.user_model import AI_EXPERT_EMAIL
from user.tests.helpers import create_random_authenticated_user

_BODY = '<h2 id="aims">Aims</h2><p>We test whether a cheap inhaler helps.</p>'


def _quill(text: str) -> dict:
    return {"ops": [{"insert": text}]}


class PageContextBuilderTests(TestCase):
    def setUp(self):
        self.author = create_random_authenticated_user("pa_author")
        self.reviewer = create_random_authenticated_user("pa_reviewer")
        self.reviewer.first_name, self.reviewer.last_name = "Dana", "Whitfield"
        self.reviewer.save()
        self.post = create_post(
            created_by=self.author,
            document_type=PREREGISTRATION,
            title="Inhaled therapy for mild asthma",
            renderable_text="fallback text",
        )
        self.builder = PageContextBuilder()

    def _comment(self, text, *, thread_type=COMMUNITY_REVIEW, user=None, assessed=None):
        user = user or self.reviewer
        thread = RhCommentThreadModel.objects.create(
            content_object=self.post,
            thread_type=thread_type,
            created_by=user,
            updated_by=user,
        )
        comment = RhCommentModel.objects.create(
            comment_content_json=_quill(text),
            thread=thread,
            created_by=user,
            updated_by=user,
            comment_type=COMMUNITY_REVIEW
            if thread_type == COMMUNITY_REVIEW
            else GENERIC_COMMENT,
        )
        if assessed is not None:
            Review.objects.create(
                content_type=ContentType.objects.get_for_model(RhCommentModel),
                object_id=comment.id,
                unified_document=self.post.unified_document,
                created_by=user,
                score=4.0,
                is_assessed=assessed,
            )
        return comment

    def test_reads_body_funding_rfp_reviews_insights_and_updates(self):
        # Arrange
        Fundraise.objects.create(
            created_by=self.author,
            unified_document=self.post.unified_document,
            goal_amount=50000,
            end_date=datetime(2027, 3, 1, tzinfo=UTC),
        )
        rfp = create_post(created_by=self.author, document_type=GRANT, title="RFP")
        grant = Grant.objects.create(
            created_by=self.author,
            unified_document=rfp.unified_document,
            amount=100000,
            currency="USD",
            organization="Asthma Fund",
            description="Funds asthma trials.",
        )
        GrantApplication.objects.create(
            grant=grant, preregistration_post=self.post, applicant=self.author
        )
        ai_user, _ = User.objects.get_or_create(
            email=AI_EXPERT_EMAIL, defaults={"username": "ai_expert_pa"}
        )
        ai_comment = self._comment("AI review text.", user=ai_user)
        assessed = self._comment("Assessed review text.", assessed=True)
        self._comment("Unassessed review text.", assessed=False)
        self._comment("A plain comment.", thread_type=GENERIC_COMMENT)
        update = self._comment(
            "We started recruiting.", thread_type=AUTHOR_UPDATE, user=self.author
        )
        review = ProposalReview.objects.create(
            created_by=self.author, unified_document=self.post.unified_document
        )
        insight = ProposalKeyInsight.objects.create(
            proposal_review=review, status=Status.COMPLETED, tldr="Cheap and simple."
        )
        ProposalKeyInsightItem.objects.create(
            key_insight=insight,
            item_type=KeyInsightItemType.WEAKNESS,
            label="Small sample",
        )

        # Act
        context = self.builder.build(self.post, body_html=_BODY)

        # Assert
        by_key = {s.key: s for s in context.sources}
        self.assertEqual(list(by_key), ["P1", "F1", "R1", "A1", "V1", "K1", "U1"])
        self.assertEqual(by_key["P1"].target["heading_id"], "aims")
        self.assertEqual(
            by_key["F1"].text,
            "Funding goal: $50,000\nDeadline: March 1, 2027\nFunding status: open",
        )
        self.assertEqual(by_key["R1"].target, {"rfp_post_id": rfp.id})
        self.assertEqual(by_key["A1"].target["comment_id"], ai_comment.id)
        self.assertEqual(by_key["V1"].target["comment_id"], assessed.id)
        self.assertEqual(by_key["V1"].author_name, "Dana Whitfield")
        self.assertFalse(by_key["K1"].quotable)
        self.assertIn("Weakness: Small sample", by_key["K1"].text)
        self.assertEqual(by_key["U1"].target["comment_id"], update.id)
        all_text = " ".join(s.text for s in context.sources)
        self.assertNotIn("Unassessed", all_text)
        self.assertNotIn("plain comment", all_text)

    def test_unassessed_reviews_and_comments_do_not_change_the_hash(self):
        # Arrange
        before = self.builder.build(self.post, body_html=_BODY).content_hash

        # Act
        self._comment("Spam review.", assessed=False)
        self._comment("Spam comment.", thread_type=GENERIC_COMMENT)
        after = self.builder.build(self.post, body_html=_BODY).content_hash

        # Assert
        self.assertEqual(before, after)

    def test_hash_changes_with_the_body_and_assessments(self):
        # Arrange
        first = self.builder.build(self.post, body_html=_BODY).content_hash

        # Act
        edited = self.builder.build(
            self.post, body_html=_BODY + "<p>More.</p>"
        ).content_hash
        self._comment("Assessed.", assessed=True)
        assessed = self.builder.build(self.post, body_html=_BODY).content_hash

        # Assert
        self.assertEqual(len({first, edited, assessed}), 3)

    def test_expired_fundraise_reads_as_expired(self):
        # Arrange
        Fundraise.objects.create(
            created_by=self.author,
            unified_document=self.post.unified_document,
            goal_amount=1000,
            end_date=datetime.now(UTC) - timedelta(days=1),
        )

        # Act
        context = self.builder.build(self.post, body_html=_BODY)

        # Assert
        self.assertIn("Funding status: expired", context.source("F1").text)

    def test_falls_back_to_renderable_text(self):
        # Act
        context = self.builder.build(self.post, body_html="")

        # Assert
        self.assertEqual(context.source("P1").text, "fallback text")
        self.assertIsNone(context.source("P1").target["heading"])


class AvailabilityTests(TestCase):
    def test_switches_default_off_and_free_text_needs_both(self):
        # Act / Assert
        with override_settings(PAGE_ASK_ENABLED=False, PAGE_ASK_FREE_TEXT_ENABLED=True):
            self.assertFalse(availability.is_enabled())
            self.assertFalse(availability.is_free_text_enabled())
        with override_settings(PAGE_ASK_ENABLED=True, PAGE_ASK_FREE_TEXT_ENABLED=True):
            self.assertTrue(availability.is_free_text_enabled())

    def test_only_proposals_are_eligible(self):
        # Arrange
        user = create_random_authenticated_user("pa_elig")
        proposal = create_post(created_by=user, document_type=PREREGISTRATION)
        discussion = create_post(created_by=user)

        # Act / Assert
        self.assertFalse(availability.is_eligible_post(discussion))
        proposal.unified_document.is_removed = True
        proposal.unified_document.save()
        self.assertFalse(availability.is_eligible_post(proposal))
