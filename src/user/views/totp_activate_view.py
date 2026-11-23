from dj_rest_auth.mfa.views import TOTPActivateView as BaseTOTPActivateView
from rest_framework.request import Request
from rest_framework.response import Response

from user.services.mfa_email_code_service import MfaEmailCodeService
from user.throttles import TOTPActivateThrottle


class TOTPActivateView(BaseTOTPActivateView):
    """Enable MFA only for someone who can also read the account's email."""

    throttle_classes = [TOTPActivateThrottle]

    def get(self, request: Request, *args, **kwargs) -> Response:
        """Start MFA setup and email the code needed to confirm it."""
        response = super().get(request, *args, **kwargs)
        MfaEmailCodeService().send_code(request.user)
        return response
