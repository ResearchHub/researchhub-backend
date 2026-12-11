from decimal import Decimal
from unittest.mock import Mock

from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APIClient

from purchase.models import FundingPool, RscExchangeRate
from purchase.services.donate_gg_service import DonateGgService
from purchase.services.partner_rfp_catalog import PartnerRfpTopic
from purchase.services.partner_rfp_import_service import PartnerRfpImportService
from user.tests.helpers import create_random_authenticated_user
from utils.test_helpers import AWSMockTestCase


@override_settings(
    DONATE_GG_PARTNER_ORGANIZATION="donate.gg",
    DONATE_GG_API_KEY="",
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
        self.sync = DonateGgService(http=self.http)
        self.client = APIClient()

    def poll(self, status, micros, *, settled="0", http_status=200):
        FundingPool.objects.filter(pk=self.pool.pk).update(donate_gg_checked_at=None)
        response = self.http.get.return_value
        response.status_code = http_status
        response.json.return_value = {
            "type": "research",
            "id": str(self.post.pk),
            "status": status,
            "stats": {"totalUsdE6": micros, "settledUsdE6": settled},
        }
        return self.sync.sync_batch()

    def feed(self):
        response = self.client.get(
            "/api/grant_feed/", {"page_size": "5", "ordering": "amount_raised"}
        )
        self.assertEqual(response.status_code, 200)
        return response.data["results"]

    def test_detail_attribution_and_settlement(self):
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
            f"https://api.donate.gg/api/v2/research/{self.post.pk}",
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
        self.assertEqual(self.poll("live", "1260991", settled="1260991"), 0)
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

    @override_settings(DONATE_GG_PARTNER_ORGANIZATION="other")
    def test_other_partner_is_untouched(self):
        # Act / Assert
        self.assertEqual(self.sync.sync_batch(), 0)
        self.http.get.assert_not_called()
