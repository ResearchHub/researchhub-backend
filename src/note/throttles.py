from rest_framework.throttling import UserRateThrottle


class NoteDraftThrottle(UserRateThrottle):
    """A connected app's model can call in a loop, so bound each user's requests."""

    scope = "note_draft"
    rate = "120/minute"
