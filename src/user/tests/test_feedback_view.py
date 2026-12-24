from unittest.mock import Mock, patch

import requests
from django.core import mail
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from user.services import feedback_service
from user.tests.helpers import create_random_authenticated_user


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    FEEDBACK_EMAIL="team@example.com",
    FEEDBACK_SLACK_WEBHOOK_URL="",
)
class FeedbackViewTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.url = reverse("feedback")

    def test_visitor_feedback_reaches_the_inbox_and_can_be_answered(self):
        # Act
        response = self.client.post(
            self.url,
            {
                "message": "Search is slow.\nEspecially on my phone.",
                "email": "visitor@example.com",
                "page": "/fund",
            },
            headers={"user-agent": "Test Browser"},
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        [email] = mail.outbox
        self.assertEqual(email.to, ["team@example.com"])
        self.assertEqual(email.reply_to, ["visitor@example.com"])
        self.assertIn("Search is slow.\nEspecially on my phone.", email.body)
        self.assertIn("Page: /fund", email.body)
        self.assertIn("Browser: Test Browser", email.body)

    def test_signed_in_feedback_is_from_the_account_not_the_typed_address(self):
        # Arrange
        user = create_random_authenticated_user("feedback")
        self.client.force_authenticate(user)

        # Act
        response = self.client.post(
            self.url, {"message": "Love it", "email": "someone-else@example.com"}
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        [email] = mail.outbox
        self.assertEqual(email.reply_to, [user.email])
        self.assertIn(f"(user {user.id})", email.subject)

    def test_address_is_optional(self):
        # Act
        response = self.client.post(self.url, {"message": "Hi"})

        # Assert
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(mail.outbox[0].reply_to, [])

    def test_markup_in_a_message_is_shown_as_text(self):
        # Act
        self.client.post(self.url, {"message": '<img src="x"> broke'})

        # Assert
        html = mail.outbox[0].alternatives[0].content
        self.assertIn("&lt;img src=&quot;x&quot;&gt; broke", html)

    def test_rejects_empty_and_oversized_messages_and_bad_addresses(self):
        for payload in (
            {"message": "   "},
            {"message": "a" * 5001},
            {"message": "Hi", "email": "not-an-address"},
        ):
            with self.subTest(payload=str(payload)[:40]):
                # Act
                response = self.client.post(self.url, payload)

                # Assert
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(mail.outbox, [])

    def test_says_so_when_the_email_is_not_sent(self):
        for outcome in ({"side_effect": OSError("SES is down")}, {"return_value": 0}):
            with (
                self.subTest(outcome=outcome),
                patch.object(EmailMultiAlternatives, "send", **outcome),
            ):
                # Act
                response = self.client.post(self.url, {"message": "Hi"})

                # Assert
                self.assertEqual(
                    response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE
                )


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    FEEDBACK_EMAIL="team@example.com",
    FEEDBACK_SLACK_WEBHOOK_URL="https://slack.example.com/hook",
    FEEDBACK_SLACK_AGENT_ID="",
)
class FeedbackSlackTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.url = reverse("feedback")
        patcher = patch.object(
            feedback_service.requests, "post", return_value=Mock(ok=True)
        )
        self.slack_post = patcher.start()
        self.addCleanup(patcher.stop)

    def test_posts_to_the_channel_instead_of_emailing(self):
        # Act
        response = self.client.post(
            self.url,
            {
                "message": "Search is slow.\nOn my phone.",
                "email": "visitor@example.com",
                "page": "/fund",
            },
            headers={"user-agent": "Test Browser"},
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(mail.outbox, [])
        self.assertEqual(
            self.slack_post.call_args.args, ("https://slack.example.com/hook",)
        )
        self.assertEqual(
            self.slack_post.call_args.kwargs["json"]["text"],
            "*New feedback*\n> Search is slow.\n> On my phone.\n\n"
            "From: a visitor\nEmail: visitor@example.com\n"
            "Page: /fund\nBrowser: Test Browser",
        )

    def test_feedback_cannot_notify_the_channel(self):
        # Act
        self.client.post(self.url, {"message": "<!channel> hi", "page": "<!here>"})

        # Assert
        text = self.slack_post.call_args.kwargs["json"]["text"]
        self.assertIn("> &lt;!channel&gt; hi", text)
        self.assertIn("Page: &lt;!here&gt;", text)

    @override_settings(FEEDBACK_SLACK_AGENT_ID="U123")
    def test_mentions_the_agent_outside_the_quote(self):
        # Act
        self.client.post(self.url, {"message": "Hi"})

        # Assert
        text = self.slack_post.call_args.kwargs["json"]["text"]
        self.assertIn("\n\n<@U123> please look into this", text)

    def test_emails_when_slack_does_not_take_it(self):
        for outcome in (
            {"side_effect": requests.ConnectionError("https://slack.example.com/hook")},
            {"return_value": Mock(ok=False, status_code=404)},
        ):
            with self.subTest(outcome=outcome):
                # Arrange
                mail.outbox = []
                self.slack_post.configure_mock(**{"side_effect": None, **outcome})

                # Act
                with self.assertLogs(feedback_service.logger, "ERROR") as logs:
                    response = self.client.post(self.url, {"message": "Hi"})

                # Assert
                self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
                self.assertEqual(len(mail.outbox), 1)
                self.assertNotIn("slack.example.com", "".join(logs.output))
