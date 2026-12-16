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
    # Each pass first reads the coins that fund research, at most this many
    # pages of 100, as part of its own request budget.
    COIN_PAGES = 5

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
            return self._sync_rfp(*rfp)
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
        if not self._partner_pools().exists():
            return 0
        try:
            self.sync_coins(lambda: self.sleep(60 / per_minute))
        except requests.HTTPError:
            logger.warning("Donate.gg rate limit reached; ending this pass")
            return 0
        batch = list(self._pending_rfps(started)[: per_minute * self.RUN_SECONDS // 60])
        updated = 0
        for rfp in batch:
            self.sleep(60 / per_minute)
            if timezone.now() >= deadline:
                break
            try:
                updated += self._sync_rfp(*rfp)
            except requests.HTTPError:
                logger.warning("Donate.gg rate limit reached; ending this pass")
                break
        return updated

    def sync_coins(self, wait):
        """Store the coins that fund partner RFPs, and which RFPs each funds.

        Donate.gg lists each coin with the research RFPs it has funded and what
        it gave to research in all, not to each. A coin funds one RFP as a rule,
        and then that total is what the RFP got from it. A coin Donate.gg stops
        listing, as it does for coins it hides, loses its RFPs.
        Calls `wait` before each page; raises HTTPError only on a rate limit.
        """
        coins, cursor = [], None
        for _ in range(self.COIN_PAGES):
            wait()
            items, cursor = self._fetch_coin_page(cursor)
            if items is None:
                return
            coins += items
            if cursor is None:
                break
        else:
            logger.warning("Donate.gg lists more research coins than one pass reads")
            return

        post_ids = {post_id for coin in coins for post_id in coin["post_ids"]}
        pool_by_post = dict(
            self._partner_pools()
            .filter(grant__unified_document__posts__pk__in=post_ids)
            .values_list("grant__unified_document__posts__pk", "pk")
        )
        with transaction.atomic():
            kept = []
            for coin in coins:
                pools = {pool_by_post[p] for p in coin["post_ids"] if p in pool_by_post}
                if not pools:
                    continue  # It funds another partner's research only.
                stored, _ = DonateGgCoin.objects.update_or_create(
                    chain_id=coin["chain_id"],
                    address=coin["address"],
                    defaults={
                        "name": coin["name"],
                        "symbol": coin["symbol"],
                        "research_raised_usd": coin["usd"],
                        "research_rfp_count": len(coin["post_ids"]),
                    },
                )
                stored.funding_pools.set(pools)
                kept.append(stored.pk)
            DonateGgCoin.funding_pools.through.objects.exclude(
                donateggcoin_id__in=kept
            ).delete()

    def _fetch_coin_page(self, cursor):
        """(coins, next cursor) for one page of research coins, or (None, None)."""
        key = settings.DONATE_GG_API_KEY
        params = {"beneficiaryType": "research", "limit": 100}
        if cursor:
            params["cursor"] = cursor
        try:
            response = self.http.get(
                f"{settings.DONATE_GG_API_URL}/coins",
                params=params,
                headers={"donate-api-key": key} if key else {},
                timeout=5,
            )
            response.raise_for_status()
            return self.parse_coin_page(response.json())
        except requests.HTTPError as error:
            if error.response.status_code == 429:
                raise
            logger.warning("Donate.gg coin read failed: %s", error)
        except (ValueError, TypeError, KeyError, requests.RequestException) as error:
            logger.warning("Donate.gg coin read failed: %s", error)
        return None, None

    @staticmethod
    def parse_coin_page(data):
        coins = []
        for item in data["items"]:
            micros = item["stats"]["settledUsdE6"]
            if not isinstance(micros, str) or not re.fullmatch(
                r"\d{1,19}", micros, re.ASCII
            ):
                raise ValueError("Invalid Donate.gg coin total")
            coins.append(
                {
                    "chain_id": int(item["chainId"]),
                    "address": str(item["address"]),
                    "name": _text(item.get("name"), 255),
                    "symbol": _text(item.get("symbol"), 64),
                    "usd": Decimal(micros).scaleb(-6),
                    "post_ids": {
                        int(beneficiary["id"])
                        for beneficiary in item["fundedBeneficiaries"]
                        if beneficiary.get("type") == "research"
                        and str(beneficiary.get("id")).isdigit()
                    },
                }
            )
        cursor = data.get("nextCursor")
        return coins, str(cursor) if cursor else None

    def _sync_rfp(self, post_id, pool_id, last_checked):
        """Read one RFP and store its total. Returns 1 if the total changed."""
        now = timezone.now()
        # Claim before I/O, without holding a DB lock during an HTTP request. A
        # pass and a page open that pick the same RFP read it once.
        if not FundingPool.objects.filter(
            pk=pool_id, donate_gg_checked_at=last_checked
        ).update(donate_gg_checked_at=now):
            return 0
        snapshot = self._fetch(post_id)
        return self.apply_snapshot(pool_id, now, *snapshot) if snapshot else 0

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
