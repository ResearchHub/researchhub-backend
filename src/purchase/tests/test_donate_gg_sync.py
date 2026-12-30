import base64
import hashlib
import hmac
import json
import time
from datetime import timedelta
from decimal import Decimal
from unittest.mock import DEFAULT, Mock, patch

import requests
from celery.exceptions import Retry
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from purchase.models import DonateGgCoin, FundingPool, RscExchangeRate
from purchase.services.donate_gg_service import DonateGgService
from purchase.services.partner_rfp_catalog import PartnerRfpTopic
from purchase.services.partner_rfp_import_service import PartnerRfpImportService
from purchase.tasks import refresh_donate_gg_rfp, refresh_donate_gg_rfp_after_webhook
from user.tests.helpers import create_random_authenticated_user
from utils.test_helpers import AWSMockTestCase

WEBHOOK_KEY = b"donate-gg-test-signing-key"


def signed_event(
    event_type, data, *, key=WEBHOOK_KEY, sent_at=None, version="v2", body=None
):
    """A webhook request body and headers, signed as Donate.gg signs them.

    `body` replaces the event's JSON, to sign a malformed delivery.
    """
    webhook_id = f"evt_{event_type}_{time.monotonic_ns()}"
    timestamp = str(int(time.time() if sent_at is None else sent_at))
    if body is None:
        body = json.dumps(
            {"id": webhook_id, "version": version, "type": event_type, "data": data}
        ).encode()
    signature = hmac.new(
        key, f"{webhook_id}.{timestamp}.".encode() + body, hashlib.sha256
    ).digest()
    headers = {
        "webhook-id": webhook_id,
        "webhook-timestamp": timestamp,
        "webhook-signature": "v1," + base64.b64encode(signature).decode(),
    }
    return body, headers


def stats(settled_micros):
    """Donate.gg stats with `settled_micros` paid out and $5 more still pending.

    A malformed `settled_micros` is passed through as is, for the total too.
    """
    pending = 5_000_000
    total = (
        str(int(settled_micros) + pending)
        if settled_micros.isdigit()
        else settled_micros
    )
    return {
        "totalUsdE6": total,
        "pendingUsdE6": str(pending),
        "settledUsdE6": settled_micros,
    }


@override_settings(
    DONATE_GG_PARTNER_ORGANIZATION="donate.gg",
    DONATE_GG_API_KEY="",
    DONATE_GG_WEBHOOK_SECRET="whsec_" + base64.b64encode(WEBHOOK_KEY).decode(),
    STORAGES={"default": {"BACKEND": "django.core.files.storage.InMemoryStorage"}},
)
class DonateGgSyncTests(AWSMockTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.owner = create_random_authenticated_user("donate_gg_owner")
        self.topic = PartnerRfpTopic(
            "Climate", "Climate research", "Study the climate", ()
        )
        self.importer = PartnerRfpImportService(partner_organization="donate.gg")
        self.post, _ = self.importer.import_topic(
            self.topic, owner=self.owner, is_public=True
        )
        self.pool = self.post.unified_document.grants.get().funding_pool
        self.http = Mock()
        # An RFP with money also has its coins read, in pages of 3 here; other
        # reads get the research answer each test sets on `return_value`.
        # Without `self.coins`, one unnamed coin carries the RFP's whole total.
        self.coins = None
        self.coins_route = True
        self.http.get.side_effect = lambda url, **kwargs: (
            self.coin_page(**kwargs) if url.endswith("/coins") else DEFAULT
        )
        self.sleep = Mock()
        self.sync = DonateGgService(http=self.http, sleep=self.sleep)
        self.client = APIClient()

    def coin_page(self, params, **kwargs):
        if not self.coins_route:
            return Mock(status_code=404)
        coins = self.coins
        if coins is None:
            research = self.http.get.return_value.json()
            coins = [self.coin("all", None, research["stats"]["settledUsdE6"])]
        start = int(params.get("cursor", 0))
        more = start + 3 < len(coins)
        page = {
            "items": coins[start : start + 3],
            "nextCursor": f"{start + 3}" if more else None,
        }
        return Mock(status_code=200, json=Mock(return_value=page))

    def poll(self, status, micros, *, http_status=200):
        FundingPool.objects.filter(pk=self.pool.pk).update(donate_gg_checked_at=None)
        response = self.http.get.return_value
        response.status_code = http_status
        response.json.return_value = {
            "type": "research",
            "id": str(self.post.pk),
            "status": status,
            "stats": stats(micros),
        }
        return self.sync.sync_batch()

    def feed(self):
        response = self.client.get(
            "/api/grant_feed/", {"page_size": "5", "ordering": "amount_raised"}
        )
        self.assertEqual(response.status_code, 200)
        return response.data["results"]

    def test_detail_shows_partner_total_without_moving_balances(self):
        # Arrange
        RscExchangeRate.objects.create(
            rate=0.5, price_source="COIN_GECKO", target_currency="USD"
        )
        self.pool.amount_holding = Decimal(10)
        self.pool.save(update_fields=["amount_holding"])

        # Act / Assert: a requestable RFP stays hidden even with local funds.
        self.assertEqual(self.poll("requestable", "0"), 1)
        self.assertEqual(self.feed(), [])
        self.assertEqual(self.poll("live", "1260991"), 1)
        self.http.get.assert_any_call(
            f"https://api.donate.fun/api/v2/research/{self.post.pk}",
            headers={},
            timeout=5,
        )
        self.assertEqual(self.feed(), [])
        for data in (
            self.client.get(f"/api/researchhubpost/{self.post.pk}/").data["grant"][
                "funding_pool"
            ],
            self.client.get(
                f"/api/researchhub_unified_document/{self.post.unified_document_id}/get_document_metadata/"
            ).data["grant"]["funding_pool"],
        ):
            self.assertEqual(
                data["donate_gg"],
                # Donate.gg's $1.260991, less our 9% fee.
                {
                    "live": True,
                    "usd": 1.14750181,
                    "rsc": 2.29500362,
                    "coins": [],
                    "other": {"usd": 1.14750181, "rsc": 2.29500362},
                },
            )
            self.assertEqual(data["amount_raised"]["usd"], 5)
        self.assertEqual(self.poll("live", "1260991"), 0)
        self.pool.refresh_from_db()
        self.assertEqual(self.pool.donate_gg_raised_usd, Decimal("1.260991"))
        self.assertEqual(self.pool.amount_holding, Decimal(10))
        self.assertEqual(self.pool.daf_holding_cents(), 0)
        _, created = self.importer.import_topic(self.topic, owner=self.owner)
        self.assertFalse(created)
        self.assertEqual(self.poll("requestable", "1260991"), 1)
        self.assertEqual(self.feed(), [])

    def test_sync_preserves_visible_feed_rows_amounts_and_order(self):
        # Arrange two listed RFPs, with the partner RFP ranked second.
        other, _ = PartnerRfpImportService(partner_organization="other").import_topic(
            self.topic, owner=self.owner, is_public=True, grant_amount=Decimal(20)
        )
        for post in (other, self.post):
            doc_filter = post.unified_document.document_filter
            doc_filter.is_excluded_in_feed = False
            doc_filter.save(update_fields=["is_excluded_in_feed"])
        before = self.feed()
        self.assertEqual(
            [row["content_object"]["id"] for row in before], [other.pk, self.post.pk]
        )

        # Act / Assert: even a large gift or a status change is detail-only.
        for status in ("live", "requestable"):
            self.poll(status, "100000000")
            after = self.feed()
            self.assertEqual(
                [row["content_object"] for row in after],
                [row["content_object"] for row in before],
            )
            self.assertNotIn(
                "donate_gg", after[1]["content_object"]["grant"]["funding_pool"]
            )

    def test_failed_and_stale_reads_keep_valid_snapshot(self):
        # Arrange
        self.poll("live", "123")
        self.pool.refresh_from_db()
        older_poll = self.pool.donate_gg_checked_at

        # Act
        self.poll("requestable", "1.5")
        self.poll("requestable", "0", http_status=404)
        self.sync.apply_snapshot(self.pool.pk, older_poll, False, Decimal(0))

        # Assert
        self.pool.refresh_from_db()
        self.assertTrue(self.pool.donate_gg_live)
        self.assertEqual(self.pool.donate_gg_raised_usd, Decimal("0.000123"))

    def test_hourly_pass_reads_every_rfp_once_within_rate_limit(self):
        # Arrange a second RFP in the same partner catalog.
        second, _ = self.importer.import_topic(
            PartnerRfpTopic("Oceans", "Ocean research", "Study the oceans", ()),
            owner=self.owner,
        )
        self.http.get.return_value.status_code = 200
        self.http.get.return_value.json.side_effect = lambda: {
            "type": "research",
            "id": self.http.get.call_args.args[0].rsplit("/", 1)[1],
            "status": "live",
            "stats": stats("1000000"),
        }

        # Act: a scheduled pass, then a second run soon after.
        first_pass = self.sync.sync_batch()
        second_pass = self.sync.sync_batch()

        # Assert: both RFPs and their coins were read once, 6 seconds apart
        # (10 a minute).
        self.assertEqual(first_pass, 2)
        self.assertEqual(second_pass, 0)
        reads = [
            call.args[0].rsplit("/", 1)[1] for call in self.http.get.call_args_list
        ]
        self.assertEqual(
            sorted(reads), sorted(["coins", "coins", str(self.post.pk), str(second.pk)])
        )
        self.assertEqual(self.sleep.call_args_list, [((6.0,),)] * 3)

    def test_opening_the_page_refreshes_a_stale_total(self):
        # Arrange: a pass stored $1 ten minutes ago, and $2 has come in since.
        self.poll("live", "1000000")
        self.http.get.return_value.json.return_value["stats"] = stats("2000000")
        FundingPool.objects.filter(pk=self.pool.pk).update(
            donate_gg_checked_at=timezone.now() - timedelta(minutes=10)
        )
        self.http.get.reset_mock()

        def open_page():
            response = self.client.get(f"/api/researchhubpost/{self.post.pk}/")
            self.assertEqual(response.status_code, 200)
            return response.data["grant"]["funding_pool"]["donate_gg"]["usd"]

        # Act: run the queued refresh as the worker would, after the response.
        with patch(
            "researchhub_document.views.researchhub_post_views.refresh_donate_gg_rfp"
        ) as task:
            opened = [open_page(), open_page()]
            for call in task.delay.call_args_list:
                self.sync.sync_post(*call.args)
            opened.append(open_page())

        # Assert: two opens queued two refreshes, but Donate.gg was read once
        # (the total, then its coins), and the third open found a fresh total
        # and queued nothing.
        self.assertEqual(opened, [0.91, 0.91, 1.82])  # After our 9% fee.
        self.assertEqual(task.delay.call_count, 2)
        self.assertEqual(
            [call.args[0].rsplit("/", 1)[1] for call in self.http.get.call_args_list],
            [str(self.post.pk), "coins"],
        )

    def test_page_opens_over_the_budget_leave_rfps_for_the_next_pass(self):
        # Arrange: five unread RFPs with money, so each costs two reads (the
        # total and its coins) out of the four page opens may make a minute.
        posts = [self.post] + [
            self.importer.import_topic(
                PartnerRfpTopic(f"Topic {n}", f"Topic {n} research", "Study it", ()),
                owner=self.owner,
            )[0]
            for n in range(DonateGgService.PUBLIC_PAGE_READS_PER_MINUTE)
        ]
        self.http.get.return_value.status_code = 200
        self.http.get.return_value.json.side_effect = lambda: {
            "type": "research",
            "id": self.http.get.call_args.args[0].rsplit("/", 1)[1],
            "status": "live",
            "stats": stats("1000000"),
        }

        # Act: open them all in the same minute, then run the pass.
        with patch(
            "purchase.services.donate_gg_service.timezone.now",
            return_value=timezone.now(),
        ):
            opened = [self.sync.sync_post(post.pk) for post in posts]
            passed = self.sync.sync_batch()

        # Assert: the two that fit were read; the pass read the other three.
        self.assertEqual(opened, [1, 1, 0, 0, 0])
        self.assertEqual(passed, 3)

    def test_rate_limit_keeps_totals_and_ends_the_pass(self):
        # Arrange: two RFPs with a stored, stale $1, and Donate.gg answering 429.
        self.importer.import_topic(
            PartnerRfpTopic("Oceans", "Ocean research", "Study the oceans", ()),
            owner=self.owner,
        )
        pools = FundingPool.objects.all()
        stale = timezone.now() - timedelta(minutes=10)
        pools.update(
            donate_gg_live=True, donate_gg_raised_usd=1, donate_gg_checked_at=stale
        )
        limited = requests.Response()
        limited.status_code = 429

        # Act: a page open's queued refresh, then a pass over both RFPs.
        with patch("requests.get", return_value=limited) as get:
            refresh_donate_gg_rfp(self.post.pk)
            page_reads = get.call_count
            pools.update(donate_gg_checked_at=stale)
            DonateGgService(sleep=self.sleep).sync_batch()

        # Assert: the pass stopped at its first 429 and no total was lost.
        self.assertEqual(page_reads, 1)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(
            list(pools.values_list("donate_gg_live", "donate_gg_raised_usd")),
            [(True, Decimal(1))] * 2,
        )

    @override_settings(DONATE_GG_PARTNER_ORGANIZATION="other")
    def test_other_partner_is_untouched(self):
        # Act / Assert
        self.assertEqual(self.sync.sync_batch(), 0)
        self.http.get.assert_not_called()

    def post_webhook(self, body, headers):
        return self.client.post(
            "/webhooks/donate-gg/",
            body,
            content_type="application/json",
            headers=headers,
        )

    def test_webhook_test_event_proves_the_shared_secret(self):
        # Arrange
        body, headers = signed_event("webhook.test", None)
        expected = hmac.new(
            WEBHOOK_KEY,
            f"donate.verify.v2.{headers['webhook-id']}".encode(),
            hashlib.sha256,
        ).digest()

        # Act
        response = self.post_webhook(body, headers)

        # Assert
        self.assertEqual(response.status_code, 204)
        self.assertEqual(
            response.headers["webhook-verification"],
            "v1," + base64.b64encode(expected).decode(),
        )

    def test_webhook_rejects_unsigned_and_malformed_deliveries(self):
        # Arrange: a wrong key and an old timestamp, then two correctly signed
        # bodies that are not JSON or not a v2 event.
        data = {"type": "research", "id": str(self.post.pk)}
        requests_to_reject = [
            signed_event("beneficiary.updated", data, key=b"someone else"),
            signed_event("beneficiary.updated", data, sent_at=time.time() - 301),
            signed_event("beneficiary.updated", data, body=b"not json"),
            signed_event("beneficiary.updated", data, version="v1"),
        ]

        # Act
        with patch.object(refresh_donate_gg_rfp_after_webhook, "apply_async") as task:
            statuses = [
                self.post_webhook(*request).status_code
                for request in requests_to_reject
            ]

        # Assert
        self.assertEqual(statuses, [401, 401, 400, 400])
        task.assert_not_called()

    def test_gift_events_refresh_the_total_once_seconds_later(self):
        # Arrange: a page open stored $1 seconds ago, then a $1 gift came in.
        self.poll("live", "1000000")
        self.http.get.return_value.json.return_value["stats"] = stats("2000000")
        self.http.get.reset_mock()
        gift = {
            "id": "don_1",
            "amountUsdE6": "1000000",
            "beneficiaries": [
                {"type": "research", "id": str(self.post.pk), "amountUsdE6": "1000000"},
                {"type": "charity", "id": "123", "amountUsdE6": "1000000"},
            ],
        }
        received = signed_event("donation.received", gift)
        settled = signed_event(
            "donation.settled",
            gift
            | {
                "coin": {"chainId": 101, "address": "CoinPump"},
                "beneficiaries": [
                    gift["beneficiaries"][0] | {"netUsdE6": "820000"},
                    gift["beneficiaries"][1] | {"netUsdE6": "910000"},
                ],
            },
        )

        # Act: the gift is received, delivered twice, then settled.
        with (
            self.assertLogs("purchase.services", "INFO") as logs,
            patch.object(refresh_donate_gg_rfp_after_webhook, "apply_async") as task,
        ):
            statuses = [
                self.post_webhook(*received).status_code,
                self.post_webhook(*received).status_code,
                self.post_webhook(*settled).status_code,
            ]
            for call in task.call_args_list:
                self.sync.sync_post(*call.args[0], after_webhook=True)

        # Assert: one refresh, seconds later, read the RFP and its coins
        # despite the recent read, and shows the new total less our fee.
        self.assertEqual(statuses, [204, 204, 204])
        task.assert_called_once_with((self.post.pk,), countdown=20.0)
        self.assertEqual(
            [call.args[0].rsplit("/", 1)[1] for call in self.http.get.call_args_list],
            [str(self.post.pk), "coins"],
        )
        self.assertEqual(self.donate_gg()["usd"], 1.82)
        # Each event and the read after them are logged, so a read that missed
        # a settled gift can be told apart in the logs.
        lines = [record.getMessage() for record in logs.records]
        self.assertEqual(len(lines), 4)
        self.assertIn("donation.settled", lines[2])
        self.assertIn(
            f"coin CoinPump, net settled RFP {self.post.pk} $0.820000", lines[2]
        )
        self.assertIn(f"RFP {self.post.pk} read after webhook", lines[3])
        self.assertTrue(lines[3].endswith(", changed"))

    def test_retried_delivery_queues_the_refresh_a_failed_publish_missed(self):
        # Arrange: the broker is down for the first delivery only.
        delivery = signed_event(
            "beneficiary.updated", {"type": "research", "id": str(self.post.pk)}
        )

        # Act: Donate.gg delivers, gets an error, and retries.
        with patch.object(
            refresh_donate_gg_rfp_after_webhook,
            "apply_async",
            side_effect=[ConnectionError("broker down"), None],
        ) as task:
            with self.assertRaises(ConnectionError):
                self.post_webhook(*delivery)
            retried = self.post_webhook(*delivery)

        # Assert: the retry queued the refresh the first attempt could not.
        self.assertEqual(retried.status_code, 204)
        self.assertEqual(task.call_count, 2)
        task.assert_called_with((self.post.pk,), countdown=20.0)

    def test_webhook_refresh_over_the_budget_retries(self):
        # Arrange: page opens spent this minute's reads.
        self.poll("live", "1000000")
        with patch(
            "purchase.services.donate_gg_service.timezone.now",
            return_value=timezone.now(),
        ):
            for _ in range(DonateGgService.PUBLIC_PAGE_READS_PER_MINUTE):
                DonateGgService._take_page_read()

            # Act / Assert
            with patch("requests.get") as get, self.assertRaises(Retry):
                refresh_donate_gg_rfp_after_webhook(self.post.pk)
        get.assert_not_called()

    def coin(self, address, symbol, micros, *, hidden=False, flagged=False):
        """A coin as Donate.gg lists it for this RFP, with this RFP's net share."""
        return {
            "chainId": 101,
            "address": address,
            "name": f"{symbol} coin" if symbol else None,
            "symbol": symbol,
            "hidden": hidden,
            "stats": stats(micros),
            "moderation": {
                "nameFlagged": flagged,
                "imageFlagged": False,
                "hiddenReasons": ["INAPPROPRIATE_NAME"] if hidden else [],
                "source": "AI" if hidden or flagged else None,
            },
        }

    def donate_gg(self):
        return self.client.get(f"/api/researchhubpost/{self.post.pk}/").data["grant"][
            "funding_pool"
        ]["donate_gg"]

    def breakdown(self):
        """(symbol, usd, hidden) per listed coin, then the unnamed rest in USD."""
        data = self.donate_gg()
        coins = [
            (c["symbol"], c["amount"] and c["amount"]["usd"], c["hidden"])
            for c in data["coins"]
        ]
        return coins, data["other"]["usd"]

    def test_rfp_total_is_the_net_sum_of_its_coins(self):
        # Arrange: Donate.gg reports $50 gross for this RFP. After its fees,
        # three coins gave $15, $10 and $10, one $3 under a flagged name and one
        # $2 that Donate.gg hides.
        self.coins = [
            self.coin("b", "B", "10000000"),
            self.coin("a", "A", "15000000"),
            self.coin("c", "C", "10000000"),
            self.coin("flagged", "RUDE", "3000000", flagged=True),
            self.coin("hidden", "WORSE", "2000000", hidden=True),
        ]

        # Act
        self.poll("live", "50000000")

        # Assert: the total is the coins' $40, less our 9% fee. Named coins come
        # biggest first; the flagged and hidden ones are the rest, unnamed.
        self.assertEqual(
            self.breakdown(),
            ([("A", 13.65, False), ("B", 9.1, False), ("C", 9.1, False)], 4.55),
        )
        self.assertEqual(self.donate_gg()["usd"], 36.4)
        coins_url = f"https://api.donate.fun/api/v2/research/{self.post.pk}/coins"
        query = {"moderation": "all", "statsMode": "net", "limit": 100}
        self.http.get.assert_any_call(coins_url, params=query, headers={}, timeout=5)
        self.http.get.assert_any_call(
            coins_url, params={**query, "cursor": "3"}, headers={}, timeout=5
        )

        # Act: Donate.gg settles the RFP down to $0, as after a refund.
        self.http.get.reset_mock()
        self.poll("live", "0")

        # Assert: its coins are dropped without asking for them.
        self.assertEqual(self.breakdown(), ([], 0.0))
        self.assertEqual(self.http.get.call_count, 1)

    def test_rfp_without_a_coins_answer_keeps_its_total(self):
        # Arrange: Donate.gg does not serve this RFP's coins yet.
        self.coins_route = False

        # Act
        self.poll("live", "20000000")
        before_any_coins = self.donate_gg()
        self.coins_route = True
        self.poll("live", "20000000")
        self.coins_route = False
        self.poll("live", "30000000")

        # Assert: no total until the coins answer. Then $20 less our 9% fee,
        # kept while they stop answering.
        self.assertEqual(before_any_coins["live"], True)
        self.assertEqual(before_any_coins["usd"], 0.0)
        self.assertEqual(self.donate_gg()["usd"], 18.2)

    def test_read_that_loses_its_claim_stores_nothing(self):
        # Arrange: $15 of coins stored, then a slow read sees $20 while a newer
        # read claims the RFP.
        self.coins = [self.coin("a", "A", "15000000")]
        self.poll("live", "15000000")
        page = self.coin_page

        def slow_page(**kwargs):
            FundingPool.objects.filter(pk=self.pool.pk).update(
                donate_gg_checked_at=timezone.now() + timedelta(minutes=2)
            )
            return page(**kwargs)

        self.coin_page = slow_page
        self.coins = [self.coin("a", "A", "20000000")]

        # Act
        self.poll("live", "20000000")

        # Assert: neither the total nor the coins changed.
        self.assertEqual(self.breakdown(), ([("A", 13.65, False)], 0.0))

    def test_moderators_hide_a_coin_and_its_money_stays_unnamed(self):
        # Arrange
        self.coins = [
            self.coin("a", "A", "15000000"),
            self.coin("rude", "RUDE", "5000000"),
        ]
        self.poll("live", "20000000")
        moderator = create_random_authenticated_user("donate_gg_mod", moderator=True)
        user = create_random_authenticated_user("donate_gg_user")
        url = f"/api/donate_gg_coin/{DonateGgCoin.objects.get(address='rude').pk}/hide/"

        # Act
        self.client.force_authenticate(user)
        forbidden = self.client.post(url, {}, format="json")
        self.client.force_authenticate(moderator)
        hidden = self.client.post(url, {}, format="json")
        moderator_view = self.breakdown()
        self.client.force_authenticate(None)
        public_view = self.breakdown()

        # Assert: the public sees $5 unnamed; moderators also see the coin, to
        # show it again.
        self.assertEqual(forbidden.status_code, 403)
        self.assertEqual(hidden.status_code, 200)
        self.assertEqual(public_view, ([("A", 13.65, False)], 4.55))
        self.assertEqual(
            moderator_view, ([("A", 13.65, False), ("RUDE", 4.55, True)], 4.55)
        )

        # Act: the coin leaves the RFP, as after a refund, then comes back.
        rude = self.coins.pop()
        self.poll("live", "20000000")
        while_gone = self.breakdown()
        self.coins.append(rude)
        self.poll("live", "20000000")

        # Assert: it stays hidden.
        self.assertEqual(while_gone, ([("A", 13.65, False)], 0.0))
        self.assertEqual(self.breakdown(), ([("A", 13.65, False)], 4.55))

        # Act: shown again.
        self.client.force_authenticate(moderator)
        self.client.post(url, {"hidden": False}, format="json")
        self.client.force_authenticate(None)

        # Assert
        self.assertEqual(
            self.breakdown(), ([("A", 13.65, False), ("RUDE", 4.55, False)], 0.0)
        )

    def test_coins_donate_gg_hides_drops_or_cannot_read(self):
        # Arrange
        self.coins = [
            self.coin("a", "A", "15000000"),
            self.coin("b", "B", "5000000"),
        ]
        self.poll("live", "20000000")

        # Act: a malformed read changes nothing.
        good_coins, self.coins = self.coins, [{"chainId": 101}]
        self.poll("live", "20000000")
        after_bad_read = self.breakdown()
        # Act: Donate.gg hides B.
        self.coins = good_coins
        self.coins[1] = self.coin("b", "B", "5000000", hidden=True)
        self.poll("live", "20000000")
        after_hiding = self.breakdown()
        # Act: B stops backing the RFP.
        self.coins = [self.coin("a", "A", "15000000")]
        self.poll("live", "20000000")

        # Assert: a hidden coin's money stays, unnamed; a coin that is gone
        # takes its money with it.
        self.assertEqual(
            after_bad_read, ([("A", 13.65, False), ("B", 4.55, False)], 0.0)
        )
        self.assertEqual(after_hiding, ([("A", 13.65, False)], 4.55))
        self.assertEqual(self.breakdown(), ([("A", 13.65, False)], 0.0))
