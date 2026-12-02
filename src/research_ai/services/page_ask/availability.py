"""Whether "Ask about this proposal" is on, and for which posts.

Both switches are off unless their env var is ``true``. Free text needs the
master switch too.
"""

from django.conf import settings

from researchhub_document.related_models.constants.document_type import (
    PREREGISTRATION,
)
from researchhub_document.related_models.researchhub_post_model import (
    ResearchhubPost,
)


def is_enabled() -> bool:
    return bool(getattr(settings, "PAGE_ASK_ENABLED", False))


def is_free_text_enabled() -> bool:
    return is_enabled() and bool(getattr(settings, "PAGE_ASK_FREE_TEXT_ENABLED", False))


def is_eligible_post(post: ResearchhubPost) -> bool:
    """A public, live proposal. The minimum length is checked on the built
    page text, which knows how much the body really holds."""
    if post.document_type != PREREGISTRATION:
        return False
    unified_document = post.unified_document
    if unified_document is None or unified_document.is_removed:
        return False
    return ResearchhubPost.objects.publicly_visible().filter(pk=post.pk).exists()
