"""Looking watchlist accounts up on X: whether the handle is real, and whose
it is.

A moderator pastes handles, which may be mistyped, renamed or suspended; X's
user lookup says which and fills in the name, bio and followers at once,
instead of when the account next posts. X bills each user it returns
($0.01 as of December 2026), once per account.
"""

import logging

from django.conf import settings
from django.utils import timezone

from research_ai.models import ProspectWatchlistAccount
from research_ai.services.prospect_signals.clients import XClient

logger = logging.getLogger(__name__)

# Accounts looked up per call; the rest wait for the next.
MAX_ACCOUNTS_PER_LOOKUP = 500
_XStatus = ProspectWatchlistAccount.XStatus


class ProspectAccountLookupService:
    """Looks up the watchlist accounts not yet looked up. The X client
    defaults to one built from ``X_BEARER_TOKEN``."""

    def __init__(self, x_client: XClient | None = None):
        self._x_client = x_client

    def look_up_unchecked(self) -> int:
        """Look up the accounts X has not been asked about; how many it
        settled. Each batch X answers is saved before the next is asked for,
        so a failure later on keeps what X already answered (and billed).
        Without an X token it does nothing. Raises ``XError`` when X
        refuses."""
        x_client = self._x_client
        if x_client is None:
            if not settings.X_BEARER_TOKEN:
                logger.warning("prospect accounts: X_BEARER_TOKEN is not set")
                return 0
            x_client = XClient(settings.X_BEARER_TOKEN)
        accounts = {
            account.handle.lower(): account
            for account in ProspectWatchlistAccount.objects.filter(
                x_status=_XStatus.UNCHECKED
            ).order_by("id")[:MAX_ACCOUNTS_PER_LOOKUP]
        }
        settled = 0
        for reply in x_client.lookup_users([a.handle for a in accounts.values()]):
            settled += _save_reply(accounts, reply)
        return settled


def _save_reply(accounts: dict[str, ProspectWatchlistAccount], reply: dict) -> int:
    """Save what one X reply says of these accounts, keyed by lowercased
    handle; how many it settled. An account it does not mention stays
    unchecked, to be asked about again."""
    now = timezone.now()
    settled = []
    for user in reply.get("data", []):
        account = accounts.get(user["username"].lower())
        if account is None:
            continue
        # X's spelling of the handle, whatever case was pasted.
        account.handle = user["username"]
        account.name = user.get("name", "")
        account.bio = user.get("description", "")
        account.followers = user.get("public_metrics", {}).get("followers_count", 0)
        account.x_status = _XStatus.FOUND
        account.updated_date = now
        settled.append(account)
    for error in reply.get("errors", []):
        if error.get("parameter") != "usernames":
            continue
        account = accounts.get(str(error.get("value", "")).lower())
        if account is None:
            continue
        account.x_status = _XStatus.NOT_FOUND
        account.updated_date = now
        settled.append(account)
    ProspectWatchlistAccount.objects.bulk_update(
        settled, ["handle", "name", "bio", "followers", "x_status", "updated_date"]
    )
    return len(settled)
