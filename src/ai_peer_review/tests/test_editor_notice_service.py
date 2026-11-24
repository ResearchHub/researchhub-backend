from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.contenttypes.models import ContentType
from django.test import SimpleTestCase, TestCase, override_settings

from ai_peer_review.models import (
    KeyInsightItemType,
    ProposalKeyInsight,
    ProposalKeyInsightItem,
    ProposalReview,
    Status,
)
from ai_peer_review.services.editor_notice_service import (
    AIReviewReadyNoticeService,
    get_proposal_hub_editors,
)
from ai_peer_review.tasks import (
    auto_run_proposal_key_insights_for_ud,
    guarded_run_proposal_key_insights,
)
from hub.models import Hub
from hub.tests.helpers import create_hub
from notification.models import Notification
from purchase.models import Grant
from researchhub_access_group.constants import SENIOR_EDITOR
from researchhub_access_group.models import Permission
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
)
from user.related_models.user_model import AI_EXPERT_EMAIL, User
from user.tests.helpers import create_hub_editor, create_random_authenticated_user
from utils.slack import SlackWebhookClient

WEBHOOK = "https://hooks.slack.example/T000/B000/XXXX"


class SlackWebhookClientTests(SimpleTestCase):
    def test_skips_without_url(self):
        # Arrange
        http = MagicMock()

        # Act
        sent = SlackWebhookClient("", http=http).post("hi")

        # Assert
        self.assertFalse(sent)
        http.post.assert_not_called()

    def test_posts_json_text(self):
        # Arrange
        http = MagicMock()

        # Act
        sent = SlackWebhookClient(WEBHOOK, http=http).post("hi")

        # Assert
        self.assertTrue(sent)
        http.post.assert_called_once()
        args, kwargs = http.post.call_args
        self.assertEqual(args[0], WEBHOOK)
        self.assertEqual(kwargs["json"], {"text": "hi"})
        self.assertIn("timeout", kwargs)

    def test_failure_is_logged_not_raised(self):
        # Arrange
        http = MagicMock()
        http.post.side_effect = RuntimeError("network down")

        # Act
        sent = SlackWebhookClient(WEBHOOK, http=http).post("hi")

        # Assert
        self.assertFalse(sent)


class AIReviewReadyNoticeTests(TestCase):
    def setUp(self):
        User.objects.create(
            email=AI_EXPERT_EMAIL,
            first_name="AI",
            last_name="Expert",
            is_official_account=True,
        )
        self.owner = create_random_authenticated_user("notice_owner")
        self.editor, self.hub = create_hub_editor("notice_editor", "Notice Hub")
        self.second_hub = create_hub("Notice Second Hub")
        self.second_editor = create_random_authenticated_user("notice_editor2")
        for hub in (self.hub, self.second_hub):
            # One editor in both hubs must still get one notice.
            Permission.objects.create(
                access_type=SENIOR_EDITOR,
                content_type=ContentType.objects.get_for_model(Hub),
                object_id=hub.id,
                user=self.second_editor,
            )
        self.outside_editor, _ = create_hub_editor("notice_outside", "Outside Hub")

        grant_post = create_post(
            created_by=self.owner, document_type=GRANT, title="Grant"
        )
        self.grant = Grant.objects.create(
            created_by=self.owner,
            unified_document=grant_post.unified_document,
            amount=Decimal(1000),
            currency="USD",
            organization="Org",
            description="RFP",
            short_title="Rare disease RFP",
        )
        self.post = create_post(
            created_by=self.owner,
            document_type=PREREGISTRATION,
            title="Test <proposal> & co",
        )
        self.ud = self.post.unified_document
        self.ud.hubs.add(self.hub, self.second_hub)
        self.review = ProposalReview.objects.create(
            created_by=self.owner,
            unified_document=self.ud,
            grant=self.grant,
            status=Status.COMPLETED,
            overall_score_numeric=4,
        )
        self.ki = ProposalKeyInsight.objects.create(
            proposal_review=self.review, status=Status.COMPLETED
        )
        for item_type, label in (
            (KeyInsightItemType.STRENGTH, "S1"),
            (KeyInsightItemType.STRENGTH, "S2"),
            (KeyInsightItemType.WEAKNESS, "W1"),
        ):
            ProposalKeyInsightItem.objects.create(
                key_insight=self.ki, item_type=item_type, label=label
            )

    def _service(self, webhook=WEBHOOK):
        self.http = MagicMock()
        return AIReviewReadyNoticeService(
            slack=SlackWebhookClient(webhook, http=self.http)
        )

    def _notices(self):
        return Notification.objects.filter(
            notification_type=Notification.AI_REVIEW_READY
        )

    def test_recipients_are_editors_of_the_proposal_hubs(self):
        # Act
        editors = set(get_proposal_hub_editors(self.ud))

        # Assert
        self.assertEqual(editors, {self.editor, self.second_editor})

    def test_recipients_empty_without_hubs(self):
        # Arrange
        self.ud.hubs.clear()

        # Act
        editors = list(get_proposal_hub_editors(self.ud))

        # Assert
        self.assertEqual(editors, [])

    def test_sends_one_notice_per_editor_and_one_slack_post(self):
        # Act
        with self.captureOnCommitCallbacks(execute=False):
            sent = self._service().send(self.review.id)

        # Assert
        self.assertEqual(sent, 2)
        notices = self._notices()
        self.assertEqual(
            set(notices.values_list("recipient_id", flat=True)),
            {self.editor.id, self.second_editor.id},
        )
        notice = notices.first()
        self.assertEqual(notice.unified_document_id, self.ud.id)
        self.assertEqual(notice.object_id, self.post.id)
        body_text = "".join(part["value"] for part in notice.body)
        self.assertIn("AI review and key insights are ready", body_text)
        self.http.post.assert_called_once()
        text = self.http.post.call_args.kwargs["json"]["text"]
        self.assertIn("Test &lt;proposal&gt; &amp; co", text)
        self.assertIn("Rare disease RFP", text)
        self.assertIn("4/5", text)
        self.assertIn("2 strengths", text)
        self.assertIn("1 weaknesses", text)
        self.assertIn(self.ud.frontend_view_link(), text)

    def test_no_slack_post_without_webhook(self):
        # Act
        with self.captureOnCommitCallbacks(execute=False):
            sent = self._service(webhook="").send(self.review.id)

        # Assert
        self.assertEqual(sent, 2)
        self.http.post.assert_not_called()

    def test_nothing_sent_when_key_insights_failed(self):
        # Arrange
        self.ki.status = Status.FAILED
        self.ki.save()

        # Act
        sent = self._service().send(self.review.id)

        # Assert
        self.assertEqual(sent, 0)
        self.assertFalse(self._notices().exists())
        self.http.post.assert_not_called()

    def test_slack_failure_does_not_raise(self):
        # Arrange
        service = self._service()
        self.http.post.side_effect = RuntimeError("down")

        # Act
        with self.captureOnCommitCallbacks(execute=False):
            sent = service.send(self.review.id)

        # Assert
        self.assertEqual(sent, 2)


class KeyInsightsTaskNoticeTests(SimpleTestCase):
    @patch("ai_peer_review.tasks.AIReviewReadyNoticeService")
    @patch("ai_peer_review.tasks.ProposalKeyInsightsService")
    @patch("ai_peer_review.tasks.AutoRunGuardsService")
    @patch("ai_peer_review.tasks.ProposalReview")
    def _run(
        self,
        mock_review_model,
        mock_guards,
        mock_ki_service,
        mock_notice,
        *,
        notify,
        ki_status=Status.COMPLETED,
        run_error=None,
        notice_error=None,
    ):
        mock_guards.should_skip_key_insights.return_value = (False, "")
        if run_error:
            mock_ki_service.return_value.run.side_effect = run_error
        else:
            mock_ki_service.return_value.run.return_value = SimpleNamespace(
                status=ki_status
            )
        if notice_error:
            mock_notice.return_value.send.side_effect = notice_error
        guarded_run_proposal_key_insights(7, True, notify_editors=notify)
        return mock_notice

    def test_notifies_after_review_run(self):
        # Act
        mock_notice = self._run(notify=True)

        # Assert
        mock_notice.return_value.send.assert_called_once_with(7)

    def test_no_notice_on_rerun_after_award(self):
        # Act
        mock_notice = self._run(notify=False)

        # Assert
        mock_notice.return_value.send.assert_not_called()

    def test_no_notice_when_key_insights_failed(self):
        # Act
        failed = self._run(notify=True, ki_status=Status.FAILED)
        raised = self._run(notify=True, run_error=RuntimeError("llm"))

        # Assert
        failed.return_value.send.assert_not_called()
        raised.return_value.send.assert_not_called()

    def test_notice_failure_does_not_break_task(self):
        # Act / Assert (no exception)
        self._run(notify=True, notice_error=RuntimeError("boom"))

    @patch("ai_peer_review.tasks.guarded_run_proposal_key_insights.delay")
    @patch("ai_peer_review.tasks.ProposalReview")
    def test_only_the_finished_review_is_announced(self, mock_review_model, delay):
        # Arrange
        qs = mock_review_model.objects.filter.return_value
        qs.values_list.return_value = [3, 5]

        # Act
        auto_run_proposal_key_insights_for_ud(1, force=True, notify_review_id=5)

        # Assert
        delay.assert_any_call(3, True, notify_editors=False)
        delay.assert_any_call(5, True, notify_editors=True)


@override_settings(SLACK_EDITORS_WEBHOOK_URL="")
class NoticeServiceDefaultsTests(SimpleTestCase):
    def test_uses_setting_for_webhook(self):
        # Act
        service = AIReviewReadyNoticeService(notifications=MagicMock())

        # Assert
        self.assertFalse(service.slack.is_configured)
