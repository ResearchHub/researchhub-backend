"""Tokens as the authorization server issues them, for tests of delegated APIs.

Tests using these set ``OAUTH_ENABLED`` and point ``OAUTH_MCP_RESOURCE`` and
``OAUTH_API_RESOURCE`` at the resources below.
"""

import uuid
from datetime import timedelta

from django.utils import timezone
from oauth2_provider.models import get_access_token_model, get_application_model

from oauth.models import DelegatedAccessToken

AccessToken = get_access_token_model()
Application = get_application_model()

API_RESOURCE = "https://api.example.com"
MCP_RESOURCE = "https://mcp.example.com/v1/mcp"


def create_connected_application(name="AI App"):
    """A client the user connects, such as claude.ai."""
    return Application.objects.create(
        name=name,
        client_type=Application.CLIENT_PUBLIC,
        authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
        redirect_uris="http://127.0.0.1:33418/callback",
    )


def create_api_token(user, application, scope="read"):
    """
    Creates an API token as the token exchange does: issued to the MCP server
    and linked to the MCP token ``application`` holds for ``user``.
    """
    mcp_server, _ = Application.objects.get_or_create(
        name="MCP server",
        defaults={
            "client_type": Application.CLIENT_CONFIDENTIAL,
            "authorization_grant_type": Application.GRANT_CLIENT_CREDENTIALS,
        },
    )
    mcp_token = _create_token(user, application, scope, MCP_RESOURCE)
    api_token = _create_token(user, mcp_server, scope, API_RESOURCE)
    DelegatedAccessToken.objects.create(access_token=api_token, source_token=mcp_token)
    return api_token


def _create_token(user, application, scope, resource):
    return AccessToken.objects.create(
        user=user,
        application=application,
        token=uuid.uuid4().hex,
        expires=timezone.now() + timedelta(minutes=5),
        scope=scope,
        resource=[resource],
    )
