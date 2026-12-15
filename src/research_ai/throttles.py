from rest_framework.throttling import UserRateThrottle

from utils.throttles import CloudflareClientIPMixin


class AssistantProfileSearchThrottle(UserRateThrottle):
    scope = "assistant_profile_search"
    rate = "60/minute"


class AssistantPublicationsThrottle(UserRateThrottle):
    # Scrolling one page can reveal ten different authors.
    scope = "assistant_publications"
    rate = "120/minute"


class AssistantProfileWriteThrottle(UserRateThrottle):
    """A new selection queues a metered profile build."""

    scope = "assistant_profile_write"
    rate = "6/hour"


class AgentFileCreateThrottle(UserRateThrottle):
    """Each upload a user starts can cost one stored object and one extraction."""

    scope = "research_ai_file_create"
    rate = "60/hour"


class AgentFileCompleteThrottle(UserRateThrottle):
    """Looser than creation: clients retry completion until the object lands."""

    scope = "research_ai_file_complete"
    rate = "300/hour"


class TranscriptionCreateThrottle(UserRateThrottle):
    """The daily budget counts only finished calls, so this bounds queued ones."""

    scope = "research_ai_transcription_create"
    rate = "120/hour"


class SharePostGenerateThrottle(CloudflareClientIPMixin, UserRateThrottle):
    """Anyone can share, so this bounds model calls per user (per IP when anonymous)."""

    scope = "research_ai_share_post_generate"
    rate = "30/hour"


class RecruitingFeedbackThrottle(UserRateThrottle):
    """A click per person rated, so this only bounds a script filling the table."""

    scope = "research_ai_recruiting_feedback"
    rate = "60/minute"
