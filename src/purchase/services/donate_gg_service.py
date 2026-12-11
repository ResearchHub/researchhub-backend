import logging
import re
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
    # Public reads allow 20 per minute. Rotate through the entire catalog,
    # including requestable RFPs that a Donate user could activate at any time.
    PUBLIC_BATCH_SIZE = 15
    KEYED_BATCH_SIZE = 45
    # Beat starts a run every minute. Stop early so runs don't overlap and
    # together pass the partner's per-minute limit.
    RUN_SECONDS = 50

    def __init__(self, http=requests):
        self.http = http

    def sync_batch(self):
        namespace = settings.DONATE_GG_PARTNER_ORGANIZATION
        if not namespace:
            return 0
        prefix = f"partner:{validate_partner_organization(namespace)}:"
        cutoff = timezone.now() - timedelta(minutes=1)
        batch_size = (
            self.KEYED_BATCH_SIZE
            if settings.DONATE_GG_API_KEY
            else self.PUBLIC_BATCH_SIZE
        )
        candidates = FundingPool.objects.filter(
            grant__unified_document__is_removed=False,
            grant__unified_document__posts__document_type=GRANT,
            grant__unified_document__posts__external_source_id__startswith=prefix,
        ).filter(
            Q(donate_gg_checked_at__isnull=True) | Q(donate_gg_checked_at__lt=cutoff)
        )
        batch = list(
            candidates.order_by(
                F("donate_gg_checked_at").asc(nulls_first=True), "pk"
            ).values_list(
                "grant__unified_document__posts__pk", "pk", "donate_gg_checked_at"
            )[:batch_size]
        )
        updated = 0
        deadline = timezone.now() + timedelta(seconds=self.RUN_SECONDS)
        for post_id, pool_id, last_checked in batch:
            now = timezone.now()
            if now >= deadline:
                break
            # Claim before I/O, without holding a DB lock during an HTTP request.
            if not FundingPool.objects.filter(
                pk=pool_id, donate_gg_checked_at=last_checked
            ).update(donate_gg_checked_at=now):
                continue
            try:
                response = self.http.get(
                    f"{settings.DONATE_GG_API_URL.rstrip('/')}/research/{post_id}",
                    headers={"donate-api-key": settings.DONATE_GG_API_KEY}
                    if settings.DONATE_GG_API_KEY
                    else {},
                    timeout=5,
                )
                if response.status_code == 404:
                    continue  # The production catalog may not have been loaded yet.
                response.raise_for_status()
                live, usd = self.parse_response(post_id, response.json())
            except (ValueError, requests.RequestException) as error:
                logger.warning("Donate.gg sync failed for RFP %s: %s", post_id, error)
                if (
                    isinstance(error, requests.HTTPError)
                    and error.response.status_code == 429
                ):
                    break
                continue
            updated += self.apply_snapshot(pool_id, now, live, usd)
        return updated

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
        if not isinstance(micros, str) or not re.fullmatch(r"[0-9]{1,19}", micros):
            raise ValueError("Invalid Donate.gg USD total")
        return data["status"] == "live", Decimal(micros).scaleb(-6)

    @staticmethod
    def apply_snapshot(pool_id, checked_at, live, usd):
        return (
            FundingPool.objects.filter(pk=pool_id, donate_gg_checked_at=checked_at)
            .exclude(donate_gg_live=live, donate_gg_raised_usd=usd)
            .update(donate_gg_live=live, donate_gg_raised_usd=usd)
        )
