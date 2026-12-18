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


class DonateGgBusyError(Exception):
    """Donate.gg can't be read now: the page budget is spent or it rate-limited us."""


class DonateGgService:
    # Donate.gg totals change throughout the day. Opening an RFP's page, the only
    # place its total is shown, refreshes that RFP; an hourly pass over the whole
    # catalog keeps the rest about an hour behind at most. The pass includes
    # requestable RFPs, which a Donate user could activate at any time.
    #
    # Donate.gg allows 20 requests in any minute without a key, and our key
    # 1,000. The pass and page opens each have their own share of that. Page
    # opens are counted per clock minute, so two full counts can land within
    # one minute: the pass plus twice the page share must stay under the limit.
    PUBLIC_REQUESTS_PER_MINUTE = 10
    KEYED_REQUESTS_PER_MINUTE = 600
    PUBLIC_PAGE_READS_PER_MINUTE = 4
    KEYED_PAGE_READS_PER_MINUTE = 150
    # Beat starts a pass every hour. Stop early so passes never overlap; a
    # catalog too big for one pass continues, oldest first, in the next.
    RUN_SECONDS = 50 * 60
    # However often a page is opened, or a pass is run by hand, each RFP is read
    # at most once in this window.
    RECHECK_AFTER = timedelta(minutes=1)
    # A webhook says an RFP's gifts or listing changed. Donate.gg's cached reads
    # can lag behind its events, so the read waits for the cache to catch up;
    # repeat deliveries and bursts of events in that time share it. A read that
    # still finds the old total is corrected by a later page open or the pass.
    WEBHOOK_REFRESH_DELAY = timedelta(seconds=20)
    # An RFP with money on Donate.gg also has its coins read, a page of 100 per
    # request in the same budget. All of an RFP's money comes through coins, so
    # their net amounts, after Donate.gg's fees, add up to its total. An RFP
    # with more pages than this keeps its stored total.
    COINS_PER_PAGE = 100
    COIN_PAGES = 10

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

    def sync_post(self, post_id, *, after_webhook=False):
        """Refresh one RFP, unless it was read within RECHECK_AFTER.

        Over the page budget it stays unclaimed, for a later open or the pass.

        After a webhook it is read however recently it was read, since the event
        may be newer than that read. Webhook reads share the page budget; over it,
        or when rate-limited, DonateGgBusyError is raised so the task can retry.
        """
        if not settings.DONATE_GG_PARTNER_ORGANIZATION:
            return 0
        recheck_after = timedelta(0) if after_webhook else self.RECHECK_AFTER
        rfp = (
            self._pending_rfps(timezone.now(), recheck_after)
            .filter(grant__unified_document__posts__pk=post_id)
            .first()
        )
        if rfp is None:
            return 0

        def take_request():
            if self._take_page_read():
                return True
            if after_webhook:
                raise DonateGgBusyError
            return False

        if not take_request():
            return 0
        try:
            changed = self._sync_rfp(*rfp, take_request=take_request)
        except requests.HTTPError:
            if after_webhook:
                raise DonateGgBusyError from None
            logger.warning("Donate.gg rate limit reached; RFP %s not read", post_id)
            return 0
        if after_webhook:
            # Paired with the webhook's log line: an unchanged total after a
            # settled gift means the read came too soon for Donate.gg's cache.
            total = (
                FundingPool.objects.filter(pk=rfp[1])
                .values_list("donate_gg_raised_usd", flat=True)
                .first()
            )
            logger.info(
                "Donate.gg RFP %s read after webhook: total %s, %s",
                post_id,
                total,
                "changed" if changed else "unchanged",
            )
        return changed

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

        `take_request` is called before each coin page and returns whether it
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
        live, gross_usd = snapshot
        coins = self._fetch_coins(post_id, take_request) if gross_usd else []
        if coins is None:
            return self.apply_snapshot(pool_id, now, live)
        net_usd = sum((coin["usd"] for coin in coins), Decimal(0))
        with transaction.atomic():
            # A read that outlasts RECHECK_AFTER can lose its claim to a newer
            # one; the lock keeps that from happening between check and write.
            if (
                not FundingPool.objects.select_for_update()
                .filter(pk=pool_id, donate_gg_checked_at=now)
                .exists()
            ):
                return 0
            self.apply_coins(pool_id, coins)
            return self.apply_snapshot(pool_id, now, live, net_usd)

    def _fetch_coins(self, post_id, take_request):
        """Every coin that gave to one RFP, with its net share.

        None without a full answer.
        """
        coins, cursor = [], None
        for _ in range(self.COIN_PAGES):
            if not take_request():
                return None
            page = self._fetch_coin_page(post_id, cursor)
            if page is None:
                return None
            items, cursor = page
            coins += items
            if cursor is None:
                return coins
        logger.warning("Donate.gg RFP %s has too many coins to read", post_id)
        return None

    def _fetch_coin_page(self, post_id, cursor):
        key = settings.DONATE_GG_API_KEY
        params = {"moderation": "all", "statsMode": "net", "limit": self.COINS_PER_PAGE}
        if cursor:
            params["cursor"] = cursor
        try:
            response = self.http.get(
                f"{settings.DONATE_GG_API_URL}/research/{post_id}/coins",
                params=params,
                headers={"donate-api-key": key} if key else {},
                timeout=5,
            )
            if response.status_code == 404:
                logger.warning("Donate.gg has no coins for RFP %s", post_id)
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
        """(coins, next cursor) from a page of an RFP's coins.

        A coin Donate.gg hides, or whose name or ticker it flags, is kept
        without a name, so its money shows unnamed.
        """
        coins = []
        for item in data["items"]:
            micros = item["stats"]["settledUsdE6"]
            if not isinstance(micros, str) or not re.fullmatch(
                r"\d{1,19}", micros, re.ASCII
            ):
                raise ValueError("Invalid Donate.gg coin amount")
            named = (
                item["hidden"] is False and item["moderation"]["nameFlagged"] is False
            )
            coins.append(
                {
                    "chain_id": int(item["chainId"]),
                    "address": str(item["address"]),
                    "name": _text(item.get("name"), 255) if named else None,
                    "symbol": _text(item.get("symbol"), 64) if named else None,
                    "usd": Decimal(micros).scaleb(-6),
                }
            )
        cursor = data["nextCursor"]
        if cursor is not None and not isinstance(cursor, str):
            raise ValueError("Invalid Donate.gg cursor")
        return coins, cursor or None

    @staticmethod
    @transaction.atomic
    def apply_coins(pool_id, coins):
        """Store an RFP's coins; ones Donate.gg no longer lists drop to $0.

        Their rows stay, so a moderator's choice to hide a coin outlasts the
        coin leaving and coming back.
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
        ).update(raised_usd=0)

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
    def _pending_rfps(cls, now, recheck_after=RECHECK_AFTER):
        """(post, pool, last checked) for partner RFPs, least recently checked first."""
        cutoff = now - recheck_after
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
    # Pending gifts can still change before they land, so they wait. This read
    # is gross, so it only tells whether there is any; the coins give the net
    # total.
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
    def apply_snapshot(pool_id, checked_at, live, usd=None):
        """Store a read, unless a newer one has claimed the RFP.

        Without `usd` the stored total is kept.
        """
        pools = FundingPool.objects.filter(pk=pool_id, donate_gg_checked_at=checked_at)
        if usd is None:
            return pools.exclude(donate_gg_live=live).update(donate_gg_live=live)
        return pools.exclude(donate_gg_live=live, donate_gg_raised_usd=usd).update(
            donate_gg_live=live, donate_gg_raised_usd=usd
        )


def _text(value, max_length):
    """A display string from Donate.gg, or None when it withholds one."""
    return value.strip()[:max_length] or None if isinstance(value, str) else None
