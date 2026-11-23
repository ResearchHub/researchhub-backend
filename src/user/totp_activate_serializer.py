from dj_rest_auth.mfa.serializers import (
    TOTPActivateConfirmSerializer as BaseTOTPActivateConfirmSerializer,
)
from rest_framework import serializers

from user.services.mfa_email_code_service import MfaEmailCodeService


class TOTPActivateConfirmSerializer(BaseTOTPActivateConfirmSerializer):
    """Require the emailed code, on top of the authenticator code, to enable MFA."""

    email_code = serializers.CharField()

    def validate(self, attrs: dict) -> dict:
        """Verify the emailed code last so a mistyped authenticator code keeps it."""
        attrs = super().validate(attrs)

        user = self.context["request"].user
        if not MfaEmailCodeService().verify_code(user, attrs["email_code"]):
            raise serializers.ValidationError(
                {"email_code": "Invalid or expired code."}
            )

        return attrs
