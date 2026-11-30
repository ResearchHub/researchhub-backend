import logging
from dataclasses import dataclass
from datetime import timedelta

import jwt as pyjwt
import requests
from authlib.integrations.base_client.errors import OAuthError
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.utils import timezone

from purchase.endaoment import EndaomentClient
from purchase.models import EndaomentAccount

logger = logging.getLogger(__name__)

User = get_user_model()


@dataclass
class CallbackResult:
    """
    Result of processing an OAuth callback.
    """

    success: bool
    return_url: str | None = None
    error: str | None = None


@dataclass
class ConnectionStatus:
    """
    Endaoment connection status for a user.
    """

    connected: bool
    endaoment_user_id: str | None = None


class EndaomentService:
    """
    Service for managing Endaoment connections and operations.
    """

    def __init__(self, client: EndaomentClient | None = None):
        self.client = client or EndaomentClient()

    def get_authorization_url(self, user_id: int, return_url: str | None = None) -> str:
        """
        Generate the Endaoment OAuth authorization URL.

        Args:
            user_id: ID of the authenticated user.
            return_url: URL to redirect after OAuth completion.

        Returns:
            Authorization URL for redirecting the user.
        """
        return self.client.build_authorization_url(user_id, return_url)

    def process_callback(
        self,
        code: str | None,
        state: str,
        error: str | None = None,
    ) -> CallbackResult:
        """
        Process the OAuth callback from Endaoment.

        Args:
            code: Authorization code from Endaoment.
            state: Signed state token.
            error: Error code if user cancelled or an error occurred.
        """
        if error or not code:
            return CallbackResult(success=False, error="cancelled")

        try:
            state_data = self.client.validate_state(state)
        except signing.BadSignature:
            logger.warning("Invalid or expired Endaoment state token")
            return CallbackResult(success=False, error="invalid_state")

        user_id = state_data.get("user_id")
        code_verifier = state_data.get("code_verifier")

        if not user_id or not code_verifier:
            return CallbackResult(success=False, error="invalid_state")

        try:
            token_response = self.client.fetch_token(code, code_verifier)
            user = User.objects.get(id=user_id)
            self._save_account(user, token_response)
            logger.info("Endaoment connected for user %s", user_id)
            return CallbackResult(success=True, return_url=state_data.get("return_url"))

        except User.DoesNotExist:
            logger.error("User %s not found during Endaoment callback", user_id)
            return CallbackResult(success=False, error="error")
        except Exception:
            logger.exception("Failed to process Endaoment callback")
            return CallbackResult(success=False, error="error")

    def get_connection_status(self, user) -> ConnectionStatus:
        """
        Check if a user has an Endaoment connection.
        """
        account = EndaomentAccount.objects.filter(user=user).first()
        if account:
            return ConnectionStatus(True, account.endaoment_user_id)
        return ConnectionStatus(False)

    def disconnect(self, user) -> bool:
        """
        Disconnect a user's Endaoment account.

        Revokes the refresh token at Endaoment and deletes the local account.
        Returns True if an account was disconnected, False if none existed.
        """
        account = EndaomentAccount.objects.filter(user=user).first()
        if not account:
            return False

        if account.refresh_token:
            try:
                self.client.revoke_token(account.refresh_token)
            except Exception:
                logger.warning("Failed to revoke Endaoment token for user %s", user.id)

        account.delete()
        return True

    def get_valid_access_token(self, user) -> str | None:
        """
        Get a valid access token for the user, refreshing if necessary.

        Returns None if user has no Endaoment account.
        """
        account = EndaomentAccount.objects.filter(user=user).first()
        if not account:
            return None

        if account.is_token_expired():
            if account.refresh_token:
                try:
                    self._refresh_account_token(account)
                except OAuthError:
                    return None
            else:
                account.delete()
                return None

        return account.access_token

    def get_user_funds(self, user) -> list:
        """
        Get the user's DAFs from Endaoment.

        Returns:
            List of fund objects from Endaoment API.

        Raises:
            EndaomentAccount.DoesNotExist: If user has no Endaoment connection.
        """
        access_token = self.get_valid_access_token(user)
        if not access_token:
            raise EndaomentAccount.DoesNotExist("User has no Endaoment connection")
        return self.client.get_user_funds(access_token)

    def create_grant(
        self,
        user,
        origin_fund_id: str,
        destination_org_id: str,
        amount_cents: int,
        purpose: str,
    ) -> dict:
        """
        Create a grant request from a user's fund (DAF) to an organization.
        """
        access_token = self.get_valid_access_token(user)
        if not access_token:
            raise EndaomentAccount.DoesNotExist("User has no Endaoment connection")

        return self.client.create_async_grant(
            access_token=access_token,
            origin_fund_id=origin_fund_id,
            destination_org_id=destination_org_id,
            amount_in_cents=amount_cents,
            purpose=purpose,
        )

    def transfer_to_researchhub_fund(
        self,
        user,
        origin_fund_id: str,
        amount_cents: int,
    ) -> dict:
        """
        Create a transfer request from a user's fund (DAF) to the ResearchHub fund.
        This method is used to transfer funds from a user's DAF to the
        RH fund which is done when contributing to fundraises that use Endaoment for
        processing donations.
        """
        access_token = self.get_valid_access_token(user)
        if not access_token:
            raise EndaomentAccount.DoesNotExist("User has no Endaoment connection")

        origin_fund = self.client.get_fund_by_id(access_token, origin_fund_id)
        if not origin_fund:
            raise ValueError(f"Origin fund with ID {origin_fund_id} not found")

        chain_id = origin_fund.get("chainId")
        destination_fund_id = self._get_researchhub_fund_id(chain_id)

        return self.client.create_async_entity_transfer(
            access_token=access_token,
            origin_fund_id=origin_fund_id,
            destination_fund_id=destination_fund_id,
            amount_in_cents=amount_cents,
        )

    def pledge_daf_grant(
        self,
        user,
        receiving_fund_id: str,
        amount_cents: int,
        idempotency_key: str,
        donor_identity: dict,
    ) -> dict:
        """
        Pledge a donor's grant from a DAF outside Endaoment to a fund, so
        Endaoment can complete the pledge when the grant lands.
        """
        return self.client.create_daf_migration_pledge(
            access_token=self._require_access_token(user),
            receiving_fund_id=receiving_fund_id,
            amount_in_cents=amount_cents,
            idempotency_key=idempotency_key,
            donor_identity=donor_identity,
        )

    def cancel_pledge(self, user, pledge_id: str) -> dict:
        """Cancel a pledge whose grant will not arrive."""
        return self.client.cancel_donation_pledge(
            self._require_access_token(user), pledge_id
        )

    def get_fund_activity(self, user, fund_id: str) -> list[dict]:
        """Get a fund's most recent activities, read as ``user``."""
        return self.client.get_fund_activity(self._require_access_token(user), fund_id)

    def _require_access_token(self, user) -> str:
        """
        Get a valid access token for the user.

        Raises:
            EndaomentAccount.DoesNotExist: If the user has no Endaoment connection.
        """
        access_token = self.get_valid_access_token(user)
        if not access_token:
            raise EndaomentAccount.DoesNotExist("User has no Endaoment connection")
        return access_token

    def _get_researchhub_fund_id(self, chain_id: int) -> str:
        """
        Get the ResearchHub fund ID for a given chain ID.
        """
        fund_id = settings.ENDAOMENT_RH_FUND_IDS.get(chain_id)
        if not fund_id:
            raise ValueError(f"No ResearchHub fund configured for chain ID {chain_id}")
        return fund_id

    def transfer_between_funds(
        self,
        user,
        origin_fund_id: str,
        destination_fund_id: str,
        amount_cents: int,
    ) -> dict:
        """
        Create a transfer request from a user's fund (DAF) to another fund.
        This method is used to transfer funds from a user's DAF to the
        RH fund which is done for fundraising campaigns that use Endaoment for
        processing donations.
        """
        access_token = self.get_valid_access_token(user)
        if not access_token:
            raise EndaomentAccount.DoesNotExist("User has no Endaoment connection")

        return self.client.create_async_entity_transfer(
            access_token=access_token,
            origin_fund_id=origin_fund_id,
            destination_fund_id=destination_fund_id,
            amount_in_cents=amount_cents,
        )

    def _refresh_account_token(self, account: EndaomentAccount) -> None:
        """
        Refresh the access token for an account.
        """
        try:
            token_response = self.client.refresh_access_token(account.refresh_token)
        except OAuthError as e:
            if e.error == "invalid_grant":
                # If the token is invalid, revoked or expired, delete the account.
                # See: https://datatracker.ietf.org/doc/html/rfc6749#section-5.2
                logger.warning("Failed to refresh token for user %s", account.user.id)
                account.delete()
            else:
                logger.exception(
                    "Unexpected OAuth error refreshing token for user %s",
                    account.user.id,
                )
            raise
        except requests.RequestException:
            logger.exception(
                "Failed to refresh Endaoment token for user %s", account.user.id
            )
            raise

        account.access_token = token_response.access_token
        if token_response.refresh_token:
            account.refresh_token = token_response.refresh_token
        account.token_expires_at = timezone.now() + timedelta(
            seconds=token_response.expires_in
        )
        account.save(
            update_fields=["access_token", "refresh_token", "token_expires_at"]
        )

    def _save_account(self, user, token_response) -> EndaomentAccount:
        """
        Save (or update) the Endaoment account for a user.

        Args:
            user: The user to save the account for.
            token_response: Token response from Endaoment.
        """
        account, _ = EndaomentAccount.objects.update_or_create(
            user=user,
            defaults={
                "access_token": token_response.access_token,
                "refresh_token": token_response.refresh_token,
                "token_expires_at": timezone.now()
                + timedelta(seconds=token_response.expires_in),
                "endaoment_user_id": self._extract_user_id(token_response.id_token),
            },
        )
        return account

    @staticmethod
    def _extract_user_id(id_token: str) -> str | None:
        """
        Extract the 'sub' claim (the external Endaoment user ID) from the given
        OpenID Connect token.
        """
        try:
            claims = pyjwt.decode(id_token, options={"verify_signature": False})
            return claims.get("sub")
        except Exception:
            logger.warning("Failed to extract user ID from Endaoment ID token")
            return None

    @staticmethod
    def build_redirect_url(
        error: str | None = None, return_url: str | None = None
    ) -> str:
        """
        Build redirect URL with success or error query params.

        Args:
            error: Error code to include in URL.
            return_url: Custom return URL.

        Returns:
            Redirect URL with appropriate query parameters.
        """
        base = (
            return_url
            if EndaomentClient.is_valid_redirect_url(return_url)
            else settings.BASE_FRONTEND_URL
        )
        sep = "&" if "?" in base else "?"

        if error:
            return f"{base}{sep}endaoment_error={error}"
        return f"{base}{sep}endaoment_connected=true"
