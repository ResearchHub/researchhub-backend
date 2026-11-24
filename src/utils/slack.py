"""Post messages to Slack through an incoming webhook."""

import logging

import requests

logger = logging.getLogger(__name__)

SLACK_WEBHOOK_TIMEOUT_SECONDS = 10


class SlackWebhookClient:
    """
    Sends one message to the channel an incoming webhook points at.

    With no webhook URL (local, staging) nothing is sent and ``post`` returns
    False. Failures are logged, never raised.
    """

    def __init__(self, webhook_url: str | None, http=None) -> None:
        self.webhook_url = (webhook_url or "").strip()
        self._http = http or requests

    @property
    def is_configured(self) -> bool:
        return bool(self.webhook_url)

    def post(self, text: str, blocks: list[dict] | None = None) -> bool:
        if not self.is_configured:
            return False
        payload: dict = {"text": text}
        if blocks:
            payload["blocks"] = blocks
        try:
            response = self._http.post(
                self.webhook_url,
                json=payload,
                timeout=SLACK_WEBHOOK_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
        except Exception:
            logger.exception("Slack webhook post failed")
            return False
        return True
