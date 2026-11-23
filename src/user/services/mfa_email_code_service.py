from django.conf import settings
from django.core.cache import cache
from django.utils.crypto import constant_time_compare, get_random_string
from django.utils.safestring import mark_safe

from mailing_list.services import EmailService
from user.models import User

CODE_LENGTH = 6
CODE_TIMEOUT_SECONDS = 600
SUBJECT = "Your ResearchHub Verification Code"


class MfaEmailCodeService:
    """Email and verify the one-time code required to enable MFA."""

    def send_code(self, user: User) -> None:
        """Email the user a new code that stays valid for ten minutes."""
        code = get_random_string(CODE_LENGTH, allowed_chars="0123456789")
        cache.set(self._build_cache_key(user), code, CODE_TIMEOUT_SECONDS)
        EmailService().send_transactional_email(
            user.email,
            SUBJECT,
            {
                "body": mark_safe(
                    "<p>Enter this code to enable two-factor authentication:</p>"
                    f"<p><strong>{code}</strong></p>"
                    "<p>It expires in 10 minutes. If you did not request it, "
                    "do not share it with anyone.</p>"
                ),
                "subject": SUBJECT,
                "assets_base_url": settings.ASSETS_BASE_URL,
            },
            template="general_branded_email",
        )

    def verify_code(self, user: User, code: str) -> bool:
        """Return whether the code matches the emailed one, spending it if so."""
        cache_key = self._build_cache_key(user)
        emailed_code = cache.get(cache_key)
        if emailed_code is None or not constant_time_compare(emailed_code, code):
            return False

        cache.delete(cache_key)
        return True

    def _build_cache_key(self, user: User) -> str:
        """Build the cache key holding the user's emailed code."""
        return f"mfa_email_code:{user.id}"
