from datetime import timedelta

from django.contrib.contenttypes.models import ContentType
from django.test import override_settings
from django.utils import timezone
from oauth2_provider.models import get_access_token_model, get_application_model
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, APITestCase
from rest_framework.views import APIView

from feed.models import FeedEntry
from oauth.authentication import DelegatedTokenAuthentication
from oauth.models import DelegatedAccessToken
from purchase.models import Grant, RscExchangeRate
from purchase.related_models.grant_application_model import GrantApplication
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import (
    GRANT,
    PREREGISTRATION,
)
from researchhub_document.related_models.researchhub_post_model import ResearchhubPost
from researchhub_document.related_models.researchhub_unified_document_model import (
    ResearchhubUnifiedDocument,
)
from user.tests.helpers import create_random_authenticated_user

AccessToken = get_access_token_model()
Application = get_application_model()

API_RESOURCE = "https://api.example.com"
MCP_RESOURCE = "https://mcp.example.com/v1/mcp"


class UnscopedView(APIView):
    authentication_classes = [DelegatedTokenAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response()


class ReadAndDraftView(UnscopedView):
    authentication_classes = [DelegatedTokenAuthentication.with_scopes("read", "draft")]


@override_settings(
    OAUTH_ENABLED=True,
    OAUTH_MCP_RESOURCE=MCP_RESOURCE,
    OAUTH_API_RESOURCE=API_RESOURCE,
)
class DelegatedTokenAuthenticationTests(APITestCase):
    url = "/api/funder/funding_overview/"
    user_activity_url = "/api/activity_feed/user_activity/"

    def setUp(self):
        self.user = create_random_authenticated_user("oauth_api", moderator=True)
        RscExchangeRate.objects.create(
            rate=0.5, real_rate=0.5, price_source="COIN_GECKO", target_currency="USD"
        )
        self.application = Application.objects.create(
            name="AIApp1",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="http://127.0.0.1:33418/callback",
        )
        self.mcp_client = Application.objects.create(
            name="MCP",
            client_type=Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=Application.GRANT_CLIENT_CREDENTIALS,
        )
        self._create_api_token("api-token")

    def _create_token(
        self,
        token,
        resource,
        user=None,
        application=None,
        expires_in=timedelta(hours=1),
        scope="read",
    ):
        return AccessToken.objects.create(
            user=user or self.user,
            application=application or self.application,
            token=token,
            expires=timezone.now() + expires_in,
            scope=scope,
            resource=resource,
        )

    def _create_api_token(
        self, token, user=None, expires_in=timedelta(minutes=5), scope="read"
    ):
        """
        Creates an API token as the token exchange does, with its MCP token.
        """
        mcp_token = self._create_token(
            f"mcp-{token}", [MCP_RESOURCE], user=user, scope=scope
        )
        api_token = self._create_token(
            token,
            [API_RESOURCE],
            user=user,
            application=self.mcp_client,
            expires_in=expires_in,
            scope=scope,
        )
        DelegatedAccessToken.objects.create(
            access_token=api_token, source_token=mcp_token
        )
        return api_token

    def _get(self, token, url=None, **params):
        return self.client.get(
            url or self.url, params, HTTP_AUTHORIZATION=f"Bearer {token}"
        )

    def test_api_token_reads_the_funding_overview(self):
        # Act
        response = self._get("api-token")

        # Assert
        self.assertEqual(response.status_code, 200)

    def test_rejects_tokens_that_are_not_usable_api_tokens(self):
        # Arrange
        self._create_token("other-resource-token", ["https://other.example.com"])
        self._create_token("unbound-token", [])
        self._create_token(
            "unlinked-api-token", [API_RESOURCE], application=self.mcp_client
        )
        self._create_api_token("expired-api-token", expires_in=timedelta(seconds=-1))
        revoked = self._create_api_token("revoked-api-token")
        revoked.delegation.source_token.delete()
        inactive_user = create_random_authenticated_user("oauth_api_inactive")
        inactive_user.is_active = False
        inactive_user.save()
        self._create_api_token("inactive-user-api-token", user=inactive_user)

        cases = {
            "MCP token": "mcp-api-token",
            "other resource": "other-resource-token",
            "no resource": "unbound-token",
            "not from an exchange": "unlinked-api-token",
            "expired": "expired-api-token",
            "MCP token revoked": "revoked-api-token",
            "deactivated user": "inactive-user-api-token",
        }
        for case, token in cases.items():
            with self.subTest(case=case):
                # Act
                response = self._get(token)

                # Assert
                self.assertEqual(response.status_code, 401)

    def test_views_without_opt_in_reject_api_tokens(self):
        # Act
        response = self._get("api-token", url="/api/funder/funding_impact/")

        # Assert
        self.assertEqual(response.status_code, 401)

    def test_reading_requires_the_read_scope(self):
        # Arrange
        self._create_api_token("draft-api-token", scope="draft")

        for url in (self.url, self.user_activity_url):
            with self.subTest(url=url):
                # Act
                response = self._get("draft-api-token", url=url)

                # Assert
                self.assertEqual(response.status_code, 403)

    def test_views_that_name_no_scopes_reject_api_tokens(self):
        # Act
        response = self._get_view(UnscopedView, "api-token")

        # Assert
        self.assertEqual(response.status_code, 403)

    def test_api_token_needs_every_scope_the_view_names(self):
        # Arrange
        self._create_api_token("read-draft-api-token", scope="read draft")

        # Act
        read_only = self._get_view(ReadAndDraftView, "api-token")
        read_and_draft = self._get_view(ReadAndDraftView, "read-draft-api-token")

        # Assert
        self.assertEqual(read_only.status_code, 403)
        self.assertEqual(read_and_draft.status_code, 200)

    @staticmethod
    def _get_view(view, token):
        request = APIRequestFactory().get("/", HTTP_AUTHORIZATION=f"Bearer {token}")
        return view.as_view()(request)

    def test_api_token_ignores_the_moderator_user_id(self):
        # Act
        response = self._get("api-token", user_id=999999)

        # Assert
        # A moderator's `Token` request with this ID gets a 404
        self.assertEqual(response.status_code, 200)

    def test_api_token_reads_the_user_activity(self):
        # Act
        response = self._get("api-token", url=self.user_activity_url)

        # Assert
        self.assertEqual(response.status_code, 200)

    def test_api_token_cannot_read_another_users_activity(self):
        # Arrange
        other = create_random_authenticated_user("oauth_api_other")

        # Act
        response = self._get("api-token", url=self.user_activity_url, user_id=other.id)

        # Assert
        # A moderator's `Token` request reads it
        self.assertEqual(response.status_code, 403)

    def test_api_token_does_not_see_what_only_moderators_see(self):
        # Arrange
        pending_entry = self._create_pending_application_entry()
        first_party = self.client.get(
            self.user_activity_url,
            HTTP_AUTHORIZATION=f"Token {self.user.auth_token.key}",
        )

        # Act
        response = self._get("api-token", url=self.user_activity_url)

        # Assert
        self.assertIn(pending_entry.id, self._entry_ids(first_party))
        self.assertNotIn(pending_entry.id, self._entry_ids(response))

    def _create_pending_application_entry(self):
        """
        Creates the feed entry of an application to the user's grant that is
        awaiting moderation, which grant owners only see as moderators.
        """
        grant_post = create_post(created_by=self.user, document_type=GRANT)
        grant = Grant.objects.create(
            created_by=self.user,
            unified_document=grant_post.unified_document,
            amount=1000,
            currency="USD",
            status=Grant.OPEN,
        )
        applicant = create_random_authenticated_user("oauth_api_applicant")
        application = create_post(created_by=applicant, document_type=PREREGISTRATION)
        application.unified_document.status = ResearchhubUnifiedDocument.PENDING
        application.unified_document.save(update_fields=["status"])
        GrantApplication.objects.create(
            grant=grant, preregistration_post=application, applicant=applicant
        )

        return FeedEntry.objects.create(
            content_type=ContentType.objects.get_for_model(ResearchhubPost),
            object_id=application.id,
            unified_document=application.unified_document,
            user=applicant,
            action="PUBLISH",
            action_date=timezone.now(),
            content={},
            metrics={},
        )

    @staticmethod
    def _entry_ids(response):
        return {entry["id"] for entry in response.data["results"]}

    @override_settings(OAUTH_ENABLED=False)
    def test_api_tokens_are_rejected_while_oauth_is_disabled(self):
        # Act
        response = self._get("api-token")

        # Assert
        self.assertEqual(response.status_code, 401)
