from oauth2_provider.cimd import SafeMetadataFetcher
from oauth2_provider.settings import oauth2_settings


class SupportedMetadataFetcher(SafeMetadataFetcher):
    """
    Fetches CIMD documents like DOT, but narrows them to what this server
    supports, so DOT accepts clients that also offer something it doesn't.
    """

    def fetch(self, client_id):
        metadata, max_age = super().fetch(client_id)
        metadata = _with_supported_grant_types(metadata)
        metadata = _with_public_auth_method(metadata)
        return metadata, max_age


def _with_supported_grant_types(metadata):
    """
    DOT rejects documents that list more than one grant type besides `refresh_token`,
    and Claude's also lists the JWT bearer grant.
    """
    grant_types = metadata.get("grant_types")
    # Leave malformed lists untouched so DOT's validation rejects them
    if not isinstance(grant_types, list) or not all(
        isinstance(g, str) for g in grant_types
    ):
        return metadata

    supported = oauth2_settings.OAUTH2_GRANT_TYPES_SUPPORTED
    return {**metadata, "grant_types": [g for g in grant_types if g in supported]}


def _with_public_auth_method(metadata):
    """
    DOT only accepts public CIMD clients. ChatGPT's document prefers `private_key_jwt`
    but also lists `none` among the methods it supports, and it picks a method this
    server supports.
    """
    methods = metadata.get("token_endpoint_auth_methods_supported")
    if not isinstance(methods, list) or "none" not in methods:
        return metadata

    return {**metadata, "token_endpoint_auth_method": "none"}
