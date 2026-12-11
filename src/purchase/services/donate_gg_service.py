import logging
import re
import time
from datetime import timedelta
from decimal import Decimal

import requests
from django.conf import settings
from django.db.models import F, Q
from django.utils import timezone

from purchase.models import FundingPool
from purchase.services.partner_rfp_catalog import validate_partner_organization
from researchhub_document.related_models.constants.document_type import GRANT

logger = logging.getLogger(__name__)


class DonateGgService:
    # Donate.gg refreshes its totals once a day at an unknown time, so an
    # hourly pass over the whole catalog keeps each total at most an hour
    # behind. Requests are spaced to stay under the partner's per-minute limit
    # (public reads allow 20). The pass includes requestable RFPs, which a
    # Donate user could activate at any time.
    PUBLIC_REQUESTS_PER_MINUTE = 15
    KEYED_REQUESTS_PER_MINUTE = 45
    # Beat starts a pass every hour. Stop early so passes never overlap; a
    # catalog too big for one pass continues, oldest first, in the next.
    RUN_SECONDS = 50 * 60

    def __init__(self, http=requests, sleep=time.sleep):
        self.http = http
        self.sleep = sleep

    def sync_batch(self):
        namespace = settings.DONATE_GG_PARTNER_ORGANIZATION
        if not namespace:
            return 0
        started = timezone.now()
        deadline = started + timedelta(seconds=self.RUN_SECONDS)
        per_minute = (
            self.KEYED_REQUESTS_PER_MINUTE
            if settings.DONATE_GG_API_KEY
            else self.PUBLIC_REQUESTS_PER_MINUTE
        )
        batch = self._pending_rfps(
            namespace, started, limit=per_minute * self.RUN_SECONDS // 60
        )
        updated = 0
        for index, (post_id, pool_id, last_checked) in enumerate(batch):
            if index:
                self.sleep(60 / per_minute)
            now = timezone.now()
            if now >= deadline:
                break
            # Claim before I/O, without holding a DB lock during an HTTP request.
            if not FundingPool.objects.filter(
                pk=pool_id, donate_gg_checked_at=last_checked
            ).update(donate_gg_checked_at=now):
                continue
            try:
                snapshot = self._fetch(post_id)
            except requests.HTTPError:
                logger.warning("Donate.gg rate limit reached; ending this pass")
                break
            if snapshot:
                updated += self.apply_snapshot(pool_id, now, *snapshot)
        return updated

    @staticmethod
    def _pending_rfps(namespace, started, limit):
        """(post, pool, last checked) for partner RFPs, least recently checked first."""
        prefix = f"partner:{validate_partner_organization(namespace)}:"
        # Skip RFPs a pass checked in the last half hour, so a run started by
        # hand right after the scheduled one doesn't fetch everything again.
        cutoff = started - timedelta(minutes=30)
        candidates = FundingPool.objects.filter(
            grant__unified_document__is_removed=False,
            grant__unified_document__posts__document_type=GRANT,
            grant__unified_document__posts__external_source_id__startswith=prefix,
        ).filter(
            Q(donate_gg_checked_at__isnull=True) | Q(donate_gg_checked_at__lt=cutoff)
        )
        return list(
            candidates.order_by(
                F("donate_gg_checked_at").asc(nulls_first=True), "pk"
            ).values_list(
                "grant__unified_document__posts__pk", "pk", "donate_gg_checked_at"
            )[:limit]
        )

    def _fetch(self, post_id):
        """(live, usd) for one RFP, or None without a usable answer.

        Raises HTTPError only when Donate.gg rate-limits the pass.
        """
        key = settings.DONATE_GG_API_KEY
        try:
            response = self.http.get(
                f"{settings.DONATE_GG_API_URL}/research/{post_id}",
                headers={"donate-api-key": key} if key else {},
                timeout=5,
            )
            if response.status_code == 404:
                return None  # The production catalog may not have been loaded yet.
            response.raise_for_status()
            return self.parse_response(post_id, response.json())
        except requests.HTTPError as error:
            if error.response.status_code == 429:
                raise
            logger.warning("Donate.gg sync failed for RFP %s: %s", post_id, error)
        except (ValueError, requests.RequestException) as error:
            logger.warning("Donate.gg sync failed for RFP %s: %s", post_id, error)
        return None

    @staticmethod
    def parse_response(post_id, data):
        if (
            not isinstance(data, dict)
            or data.get("type") != "research"
            or data.get("id") != str(post_id)
        ):
            raise ValueError("Unexpected Donate.gg RFP identity")
        if data.get("status") not in ("live", "requestable"):
            raise ValueError("Unknown Donate.gg RFP status")
        stats = data.get("stats")
        micros = stats.get("totalUsdE6") if isinstance(stats, dict) else None
        if not isinstance(micros, str) or not re.fullmatch(
            r"\d{1,19}", micros, re.ASCII
        ):
            raise ValueError("Invalid Donate.gg USD total")
        return data["status"] == "live", Decimal(micros).scaleb(-6)

    @staticmethod
    def apply_snapshot(pool_id, checked_at, live, usd):
        return (
            FundingPool.objects.filter(pk=pool_id, donate_gg_checked_at=checked_at)
            .exclude(donate_gg_live=live, donate_gg_raised_usd=usd)
            .update(donate_gg_live=live, donate_gg_raised_usd=usd)
        )
