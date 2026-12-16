import base64
import hashlib
import hmac
import json
import time
from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock, patch

import requests
from celery.exceptions import Retry
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from purchase.models import FundingPool, RscExchangeRate
from purchase.services.donate_gg_service import DonateGgService
from purchase.services.partner_rfp_catalog import PartnerRfpTopic
from purchase.services.partner_rfp_import_service import PartnerRfpImportService
from purchase.tasks import refresh_donate_gg_rfp, refresh_donate_gg_rfp_after_webhook
from user.tests.helpers import create_random_authenticated_user
from utils.test_helpers import AWSMockTestCase

WEBHOOK_KEY = b"donate-gg-test-signing-key"


def signed_event(event_type, data, *, key=WEBHOOK_KEY, sent_at=None):
    """A webhook request body and headers, signed as Donate.gg signs them."""
    webhook_id = f"evt_{event_type}_{time.monotonic_ns()}"
    timestamp = str(int(time.time() if sent_at is None else sent_at))
    body = json.dumps(
        {"id": webhook_id, "version": "v2", "type": event_type, "data": data}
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
        self.sleep = Mock()
        self.sync = DonateGgService(http=self.http, sleep=self.sleep)
        self.client = APIClient()

    def poll(self, status, micros, *, http_status=200):
        FundingPool.objects.filter(pk=self.pool.pk).update(donate_gg_checked_at=None)
        response = self.http.get.return_value
        response.status_code = http_status
        response.json.return_value = {
            "type": "research",
            "id": str(self.post.pk),
            "status": status,
            "stats": {"totalUsdE6": micros},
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
        self.http.get.assert_called_with(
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
                data["donate_gg"], {"live": True, "usd": 1.260991, "rsc": 2.521982}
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
            "stats": {"totalUsdE6": "1000000"},
        }

        # Act: a scheduled pass, then a second run soon after.
        first_pass = self.sync.sync_batch()
        second_pass = self.sync.sync_batch()

        # Assert: both RFPs were read once, 6 seconds apart (10 a minute).
        self.assertEqual(first_pass, 2)
        self.assertEqual(second_pass, 0)
        self.assertEqual(
            sorted(
                call.args[0].rsplit("/", 1)[1] for call in self.http.get.call_args_list
            ),
            sorted([str(self.post.pk), str(second.pk)]),
        )
        self.sleep.assert_called_once_with(6.0)

    def test_opening_the_page_refreshes_a_stale_total(self):
        # Arrange: a pass stored $1 ten minutes ago, and $2 has come in since.
        self.poll("live", "1000000")
        self.http.get.return_value.json.return_value["stats"]["totalUsdE6"] = "2000000"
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

        # Assert: two opens queued two refreshes, but Donate.gg was read once, and
        # the third open found a fresh total and queued nothing.
        self.assertEqual(opened, [1, 1, 2])
        self.assertEqual(task.delay.call_count, 2)
        self.http.get.assert_called_once()

    def test_page_opens_over_the_budget_leave_rfps_for_the_next_pass(self):
        # Arrange: one more unread RFP than page opens may read in a minute.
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
            "stats": {"totalUsdE6": "1000000"},
        }

        # Act: open them all in the same minute, then run the pass.
        with patch(
            "purchase.services.donate_gg_service.timezone.now",
            return_value=timezone.now(),
        ):
            opened = [self.sync.sync_post(post.pk) for post in posts]
            passed = self.sync.sync_batch()

        # Assert: only the one over the budget was left, and the pass read it.
        self.assertEqual(opened, [1, 1, 1, 1, 0])
        self.assertEqual(passed, 1)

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

    def test_webhook_rejects_wrong_key_and_old_timestamp(self):
        # Arrange
        data = {"type": "research", "id": str(self.post.pk)}
        requests_to_reject = [
            signed_event("beneficiary.updated", data, key=b"someone else"),
            signed_event("beneficiary.updated", data, sent_at=time.time() - 301),
        ]

        # Act
        with patch.object(refresh_donate_gg_rfp_after_webhook, "apply_async") as task:
            statuses = [
                self.post_webhook(*request).status_code
                for request in requests_to_reject
            ]

        # Assert
        self.assertEqual(statuses, [401, 401])
        task.assert_not_called()

    def test_gift_events_refresh_the_total_once_a_minute_later(self):
        # Arrange: a page open stored $1 seconds ago, then a $1 gift came in.
        self.poll("live", "1000000")
        self.http.get.return_value.json.return_value["stats"]["totalUsdE6"] = "2000000"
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

        # Act: the gift is received, delivered twice, then settled.
        with patch.object(refresh_donate_gg_rfp_after_webhook, "apply_async") as task:
            statuses = [
                self.post_webhook(*received).status_code,
                self.post_webhook(*received).status_code,
                self.post_webhook(*signed_event("donation.settled", gift)).status_code,
            ]
        for call in task.call_args_list:
            self.sync.sync_post(*call.args[0], after_webhook=True)

        # Assert: one refresh, a minute later, read the new total despite the
        # recent read.
        self.assertEqual(statuses, [204, 204, 204])
        task.assert_called_once_with((self.post.pk,), countdown=60.0)
        self.http.get.assert_called_once()
        response = self.client.get(f"/api/researchhubpost/{self.post.pk}/")
        self.assertEqual(response.data["grant"]["funding_pool"]["donate_gg"]["usd"], 2)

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
