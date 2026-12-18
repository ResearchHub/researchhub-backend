import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
import time
from decimal import Decimal

from django.conf import settings
from django.core.cache import cache

from purchase.services.donate_gg_service import DonateGgService
from purchase.tasks import refresh_donate_gg_rfp_after_webhook

logger = logging.getLogger(__name__)


class InvalidDonateGgWebhookError(Exception):
    """The request is not a well-formed Donate.gg v2 event."""


class DonateGgWebhookService:
    """Turns Donate.gg webhook events into refreshes of the RFPs they name.

    Events only say that an RFP changed. Gifts in them may be provisional,
    repeated or out of order, so the stored total always comes from a fresh
    read of the API, never from adding up events.

    See https://docs.donate.gg/guides/webhooks.md (Standard Webhooks signing).
    """

    TIMESTAMP_TOLERANCE_SECONDS = 300
    REFRESH_EVENTS = (
        "donation.received",
        "donation.settled",
        "donation.unconfirmed",
        "donation.reconfirmed",
        "beneficiary.available",
        "beneficiary.updated",
        "beneficiary.unavailable",
    )

    def __init__(self, refresh_task=refresh_donate_gg_rfp_after_webhook, clock=time):
        self.refresh_task = refresh_task
        self.clock = clock

    def parse(self, headers, body):
        """The verified event, or None if the signature or timestamp is wrong.

        Raises InvalidDonateGgWebhookError for a signed request that isn't a v2 event.
        """
        key = self._key()
        webhook_id = headers.get("webhook-id")
        timestamp = headers.get("webhook-timestamp", "")
        if (
            key is None
            or not webhook_id
            or not timestamp.isascii()
            or not timestamp.isdigit()
            or abs(self.clock.time() - int(timestamp))
            > self.TIMESTAMP_TOLERANCE_SECONDS
        ):
            return None
        expected = hmac.new(
            key, f"{webhook_id}.{timestamp}.".encode() + body, hashlib.sha256
        ).digest()
        signatures = headers.get("webhook-signature", "").split(" ")
        if not any(self._matches(value, expected) for value in signatures):
            return None
        try:
            event = json.loads(body)
        except ValueError:
            raise InvalidDonateGgWebhookError("Body is not JSON")
        if (
            not isinstance(event, dict)
            or event.get("id") != webhook_id
            or event.get("version") != "v2"
        ):
            raise InvalidDonateGgWebhookError("Not a Donate.gg v2 event")
        return event

    def verification_proof(self, webhook_id):
        """The `webhook-verification` header that activates an endpoint."""
        digest = hmac.new(
            self._key(), f"donate.verify.v2.{webhook_id}".encode(), hashlib.sha256
        ).digest()
        return "v1," + base64.b64encode(digest).decode()

    def handle(self, event):
        """Queue a delayed refresh of each RFP the event names; returns their IDs.

        Events for an RFP within one delay share the refresh already queued, which
        runs after all of them arrived.
        """
        post_ids = self._research_ids(event.get("data"))
        self._log(event, post_ids)
        if event.get("type") not in self.REFRESH_EVENTS:
            return []
        delay = DonateGgService.WEBHOOK_REFRESH_DELAY.total_seconds()
        queued = []
        for post_id in post_ids:
            key = f"donate_gg_webhook_refresh:{post_id}"
            if cache.add(key, 1, timeout=delay):
                try:
                    self.refresh_task.apply_async((post_id,), countdown=delay)
                except Exception:
                    # Nothing was queued, so Donate.gg's retry of this delivery
                    # must be able to queue it.
                    cache.delete(key)
                    raise
                queued.append(post_id)
        return queued

    @staticmethod
    def _log(event, post_ids):
        """One line per event, to match against the reads it queues.

        A settled gift's net share to each RFP shows whether the read that
        follows already includes it.
        """
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        coin = data.get("coin") if isinstance(data.get("coin"), dict) else {}
        rows = data.get("beneficiaries")
        net = [
            f"RFP {str(row.get('id'))[:19]} ${Decimal(row['netUsdE6']).scaleb(-6):f}"
            for row in (rows if isinstance(rows, list) else [])
            if isinstance(row, dict)
            and row.get("type") == "research"
            and isinstance(row.get("netUsdE6"), str)
            and re.fullmatch(r"\d{1,19}", row["netUsdE6"], re.ASCII)
        ]
        logger.info(
            "Donate.gg webhook %s %s for RFPs %s: coin %s, net settled %s",
            str(event.get("id"))[:64],
            str(event.get("type"))[:64],
            post_ids,
            str(coin.get("address"))[:64] if coin.get("address") else None,
            ", ".join(net) or None,
        )

    @staticmethod
    def _research_ids(data):
        """RFP post IDs in a donation's beneficiaries or a beneficiary event."""
        if not isinstance(data, dict):
            return []
        rows = data.get("beneficiaries") if "beneficiaries" in data else [data]
        if not isinstance(rows, list):
            return []
        ids = []
        for row in rows:
            if not isinstance(row, dict) or row.get("type") != "research":
                continue
            post_id = row.get("id")
            if (
                isinstance(post_id, str)
                and post_id.isascii()
                and post_id.isdigit()
                and len(post_id) < 19
                and int(post_id) not in ids
            ):
                ids.append(int(post_id))
        return ids

    @staticmethod
    def _key():
        secret = settings.DONATE_GG_WEBHOOK_SECRET
        if not secret.startswith("whsec_"):
            return None
        try:
            return base64.b64decode(secret.removeprefix("whsec_"), validate=True)
        except binascii.Error:
            return None

    @staticmethod
    def _matches(value, expected):
        if not value.startswith("v1,"):
            return False
        try:
            actual = base64.b64decode(value.removeprefix("v1,"), validate=True)
        except binascii.Error:
            return False
        return hmac.compare_digest(actual, expected)
