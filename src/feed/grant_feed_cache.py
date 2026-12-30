"""Grant-feed cache helpers.

Segment / disable_cache / TTL / page windows live in ``feed.cache_segment``.
Grant discovery supports private segments. ``created_by`` remains uncached.
"""

from __future__ import annotations

from rest_framework.request import Request

from feed.cache_segment import is_cache_disabled, is_cacheable_page


def should_cache_grant_feed(request: Request) -> bool:
    """Return whether this request may use the shared public grant-feed cache."""
    if is_cache_disabled(request):
        return False
    if request.query_params.get("organization"):
        return False
    return is_cacheable_page(request)
