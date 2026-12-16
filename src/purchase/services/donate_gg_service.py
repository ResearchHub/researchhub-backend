import logging
import re
import time
from datetime import timedelta
from decimal import Decimal

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from purchase.models import DonateGgCoin, FundingPool
from purchase.services.partner_rfp_catalog import validate_partner_organization
from researchhub_document.related_models.constants.document_type import GRANT

logger = logging.getLogger(__name__)


class DonateGgService:
    # Donate.gg totals change throughout the day. Opening an RFP's page, the only
    # place its total is shown, refreshes that RFP; an hourly pass over the whole
    # catalog keeps the rest about an hour behind at most. The pass includes
    # requestable RFPs, which a Donate user could activate at any time.
    #
    # Donate.gg allows 20 requests in any minute without a key and 50 with one.
    # The pass and page opens each have their own share of that. Page opens are
    # counted per clock minute, so two full counts can land within one minute:
    # the pass plus twice the page share must stay under the limit.
    PUBLIC_REQUESTS_PER_MINUTE = 10
    KEYED_REQUESTS_PER_MINUTE = 30
    PUBLIC_PAGE_READS_PER_MINUTE = 4
    KEYED_PAGE_READS_PER_MINUTE = 8
    # Beat starts a pass every hour. Stop early so passes never overlap; a
    # catalog too big for one pass continues, oldest first, in the next.
    RUN_SECONDS = 50 * 60
    # However often a page is opened, or a pass is run by hand, each RFP is read
    # at most once in this window.
    RECHECK_AFTER = timedelta(minutes=1)
    # An RFP with money on Donate.gg also has its coins read, as one more
    # request in the same budget. One page holds the 100 biggest; the rest of
    # the money shows unnamed.
    COINS_PER_RFP = 100
    # Coin amounts come in Donate.gg's gross mode, before its fee, to match the
    # RFP total: the RFP read has no net mode yet. Both switch to "net" together.
    STATS_MODE = "gross"

    def __init__(self, http=requests, sleep=time.sleep):
        self.http = http
        self.sleep = sleep

    @classmethod
    def needs_refresh(cls, post):
        """Whether opening this RFP's page should refresh its Donate.gg total.

        An RFP no pass has read yet waits for the pass, so environments without
        the sync never queue a refresh.
        """
        return (post.external_source_id or "").startswith(
            "partner:"
        ) and FundingPool.objects.filter(
            grant__unified_document_id=post.unified_document_id,
            donate_gg_checked_at__lt=timezone.now() - cls.RECHECK_AFTER,
        ).exists()

    def sync_post(self, post_id):
        """Refresh one RFP, unless it was read within RECHECK_AFTER.

        Over the page budget it stays unclaimed, for a later open or the pass.
        """
        if not settings.DONATE_GG_PARTNER_ORGANIZATION:
            return 0
        rfp = (
            self._pending_rfps(timezone.now())
            .filter(grant__unified_document__posts__pk=post_id)
            .first()
        )
        if rfp is None or not self._take_page_read():
            return 0
        try:
            return self._sync_rfp(*rfp, take_request=self._take_page_read)
        except requests.HTTPError:
            logger.warning("Donate.gg rate limit reached; RFP %s not read", post_id)
            return 0

    @classmethod
    def _take_page_read(cls):
        """Count one page read against this minute's budget, if any is left."""
        budget = (
            cls.KEYED_PAGE_READS_PER_MINUTE
            if settings.DONATE_GG_API_KEY
            else cls.PUBLIC_PAGE_READS_PER_MINUTE
        )
        key = f"donate_gg_page_reads:{int(timezone.now().timestamp() // 60)}"
        cache.add(key, 0, timeout=120)
        return cache.incr(key) <= budget

    def sync_batch(self):
        if not settings.DONATE_GG_PARTNER_ORGANIZATION:
            return 0
        started = timezone.now()
        deadline = started + timedelta(seconds=self.RUN_SECONDS)
        per_minute = (
            self.KEYED_REQUESTS_PER_MINUTE
            if settings.DONATE_GG_API_KEY
            else self.PUBLIC_REQUESTS_PER_MINUTE
        )

        def pace():
            self.sleep(60 / per_minute)
            return True

        batch = list(self._pending_rfps(started)[: per_minute * self.RUN_SECONDS // 60])
        updated = 0
        for index, rfp in enumerate(batch):
            if index:
                pace()
            if timezone.now() >= deadline:
                break
            try:
                updated += self._sync_rfp(*rfp, take_request=pace)
            except requests.HTTPError:
                logger.warning("Donate.gg rate limit reached; ending this pass")
                break
        return updated

    def _sync_rfp(self, post_id, pool_id, last_checked, take_request):
        """Read one RFP and store its total and coins. Returns 1 if the total changed.

        `take_request` is called before the coins read and returns whether it
        may go ahead. Raises HTTPError only when Donate.gg rate-limits us.
        """
        now = timezone.now()
        # Claim before I/O, without holding a DB lock during an HTTP request. A
        # pass and a page open that pick the same RFP read it once.
        if not FundingPool.objects.filter(
            pk=pool_id, donate_gg_checked_at=last_checked
        ).update(donate_gg_checked_at=now):
            return 0
        snapshot = self._fetch(post_id)
        if not snapshot:
            return 0
        changed = self.apply_snapshot(pool_id, now, *snapshot)
        _, usd = snapshot
        if not usd:
            DonateGgCoin.objects.filter(funding_pool_id=pool_id).delete()
        elif take_request():
            coins = self._fetch_coins(post_id)
            if coins is not None:
                self.apply_coins(pool_id, coins)
        return changed

    def _fetch_coins(self, post_id):
        """The coins that gave to one RFP, biggest first, or None without an answer.

        Coins Donate.gg hides are left out, so their money shows unnamed.
        """
        key = settings.DONATE_GG_API_KEY
        try:
            response = self.http.get(
                f"{settings.DONATE_GG_API_URL}/research/{post_id}/coins",
                params={
                    "moderation": "visible",
                    "statsMode": self.STATS_MODE,
                    "limit": self.COINS_PER_RFP,
                },
                headers={"donate-api-key": key} if key else {},
                timeout=5,
            )
            if response.status_code == 404:
                logger.info("Donate.gg has no coins route for RFP %s", post_id)
                return None
            response.raise_for_status()
            return self.parse_coins(response.json())
        except requests.HTTPError as error:
            if error.response.status_code == 429:
                raise
            logger.warning("Donate.gg coin read failed for RFP %s: %s", post_id, error)
        except (ValueError, TypeError, KeyError, requests.RequestException) as error:
            logger.warning("Donate.gg coin read failed for RFP %s: %s", post_id, error)
        return None

    @staticmethod
    def parse_coins(data):
        coins = []
        for item in data["items"]:
            micros = item["stats"]["settledUsdE6"]
            if not isinstance(micros, str) or not re.fullmatch(
                r"\d{1,19}", micros, re.ASCII
            ):
                raise ValueError("Invalid Donate.gg coin amount")
            coins.append(
                {
                    "chain_id": int(item["chainId"]),
                    "address": str(item["address"]),
                    "name": _text(item.get("name"), 255),
                    "symbol": _text(item.get("symbol"), 64),
                    "usd": Decimal(micros).scaleb(-6),
                }
            )
        return coins

    @staticmethod
    @transaction.atomic
    def apply_coins(pool_id, coins):
        """Store an RFP's coins; ones Donate.gg no longer lists are dropped.

        A moderator's choice to hide a coin is kept.
        """
        kept = []
        for coin in coins:
            stored, _ = DonateGgCoin.objects.update_or_create(
                funding_pool_id=pool_id,
                chain_id=coin["chain_id"],
                address=coin["address"],
                defaults={
                    "name": coin["name"],
                    "symbol": coin["symbol"],
                    "raised_usd": coin["usd"],
                },
            )
            kept.append(stored.pk)
        DonateGgCoin.objects.filter(funding_pool_id=pool_id).exclude(
            pk__in=kept
        ).delete()

    @staticmethod
    def _partner_pools():
        namespace = validate_partner_organization(
            settings.DONATE_GG_PARTNER_ORGANIZATION
        )
        prefix = f"partner:{namespace}:"
        return FundingPool.objects.filter(
            grant__unified_document__is_removed=False,
            grant__unified_document__posts__document_type=GRANT,
            grant__unified_document__posts__external_source_id__startswith=prefix,
        )

    @classmethod
    def _pending_rfps(cls, now):
        """(post, pool, last checked) for partner RFPs, least recently checked first."""
        cutoff = now - cls.RECHECK_AFTER
        candidates = cls._partner_pools().filter(
            Q(donate_gg_checked_at__isnull=True) | Q(donate_gg_checked_at__lt=cutoff)
        )
        return candidates.order_by(
            F("donate_gg_checked_at").asc(nulls_first=True), "pk"
        ).values_list(
            "grant__unified_document__posts__pk", "pk", "donate_gg_checked_at"
        )

    def _fetch(self, post_id):
        """(live, usd) for one RFP, or None without a usable answer.

        Raises HTTPError only when Donate.gg rate-limits us.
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

    # Totals are what Donate.gg has settled: paid out to the RFP's nonprofit.
    # Pending gifts can still change before they land, so they wait.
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
        micros = stats.get("settledUsdE6") if isinstance(stats, dict) else None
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


def _text(value, max_length):
    """A display string from Donate.gg, or None when it withholds one."""
    return value.strip()[:max_length] or None if isinstance(value, str) else None
