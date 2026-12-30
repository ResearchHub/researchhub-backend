from rest_framework.throttling import UserRateThrottle


class ResearcherProfileSearchThrottle(UserRateThrottle):
    scope = "researcher_profile_search"
    rate = "60/minute"


class OpenAlexPublicationsThrottle(UserRateThrottle):
    # Scrolling one page can reveal ten different authors.
    scope = "openalex_publications"
    rate = "120/minute"


class ResearcherProfileWriteThrottle(UserRateThrottle):
    """A new selection queues a metered profile build."""

    scope = "researcher_profile_write"
    rate = "6/minute"
