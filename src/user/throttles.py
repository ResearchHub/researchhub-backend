from rest_framework.throttling import UserRateThrottle


class TOTPActivateThrottle(UserRateThrottle):
    """Bounds emailed codes and guesses at them while a user enables MFA."""

    scope = "user_totp_activate"
    rate = "10/hour"
