from datetime import date
from decimal import Decimal

from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from purchase.models import Balance, FundingPool, Grant, Purchase, RscExchangeRate
from purchase.related_models.constants.currency import USD
from reputation.models import BountyFee
from topic_pool.models import PoolQuestion, RoundCommitment
from topic_pool.services.topic_pool_service import TopicPoolService
from user.models import User
from user.tests.helpers import create_user

RATE = 0.5


class TopicPoolTestCase(TestCase):
    """A public pool with an open round, at $0.50 per RSC and a 9% fee."""

    def setUp(self):
        cache.clear()
        RscExchangeRate.objects.create(rate=RATE, real_rate=RATE, target_currency=USD)
        BountyFee.objects.all().delete()
        BountyFee.objects.create(rh_pct=Decimal("0.07"), dao_pct=Decimal("0.02"))
        self.bank = create_user(email="bank@researchhub.com")
        self.asker = create_user(email="asker@example.com", first_name="Ada")
        self.moderator = create_user(email="mod@example.com", moderator=True)
        self.pool = TopicPoolService().create_pool(
            slug="healthspan",
            name="Healthspan",
            is_public=True,
            image_url="/pools/healthspan.jpg",
            opens_on=date(2027, 1, 1),
            closes_on=date(2027, 2, 15),
        )
        self.round = self.pool.rounds.get()

    def client_for(self, user=None) -> APIClient:
        client = APIClient()
        if user is not None:
            client.force_authenticate(user)
        return client

    def people(self, count: int, prefix="backer") -> list[User]:
        return [
            create_user(email=f"{prefix}{number}@example.com")
            for number in range(count)
        ]

    def commit(self, usd, kind="RESEARCHHUB", giver=None) -> RoundCommitment:
        return RoundCommitment.objects.create(
            round=self.round,
            kind=kind,
            label=kind.title(),
            amount_usd=Decimal(usd),
            giver=giver or self.bank,
        )

    def make_question(
        self, slug="sauna", status=PoolQuestion.Status.GATHERING, **fields
    ) -> PoolQuestion:
        pot = fields.pop("document_status", "APPROVED")
        grant = TopicPoolService().create_pot(
            kind=Grant.Kind.POOL_QUESTION,
            title=f"Does {slug} slow aging in people?",
            text="I want to know.",
            slug=slug,
            author=self.asker,
            document_status=pot,
        )
        return PoolQuestion.objects.create(
            topic_pool=self.pool,
            grant=grant,
            slug=slug,
            status=status,
            asked_by=self.asker,
            **fields,
        )

    def give(self, pot: FundingPool, user: User, usd) -> Purchase:
        """A contribution as FundingPoolService records it, without the balance."""
        rsc = Decimal(usd) / Decimal(str(RATE))
        purchase = Purchase.objects.create(
            user=user,
            content_type=ContentType.objects.get_for_model(FundingPool),
            object_id=pot.id,
            purchase_method=Purchase.OFF_CHAIN,
            purchase_type=Purchase.FUNDING_POOL_CONTRIBUTION,
            paid_status=Purchase.PAID,
            amount=rsc,
            rsc_usd_rate=RATE,
        )
        pot.refresh_from_db()
        pot.amount_holding += rsc
        pot.save()
        return purchase

    def add_balance(self, user: User, rsc, credits=True) -> None:
        Balance.objects.create(
            user=user,
            content_type=ContentType.objects.get_for_model(User),
            object_id=user.id,
            amount=str(rsc),
            is_locked=credits,
            lock_type=Balance.LockType.FUNDING_CREDIT if credits else None,
        )
