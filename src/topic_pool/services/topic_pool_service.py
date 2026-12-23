from datetime import date

from django.db import transaction

from purchase.models import Grant
from purchase.services.funding_pool_service import FundingPoolService
from researchhub_document.models import ResearchhubPost, ResearchhubUnifiedDocument
from researchhub_document.related_models.constants.document_type import QUESTION
from topic_pool.models import PoolRound, TopicPool
from user.models import User


class TopicPoolService:
    """Create topic pools, and the grant and document behind a pot."""

    def __init__(self, funding_pool_service: FundingPoolService | None = None) -> None:
        self._funding_pools = funding_pool_service or FundingPoolService()

    @transaction.atomic
    def create_pot(
        self,
        *,
        kind: str,
        title: str,
        text: str,
        slug: str,
        author: User,
        document_status: str = ResearchhubUnifiedDocument.APPROVED,
    ) -> Grant:
        """Create a document with a grant and an empty funding pool behind it.

        The community account owns the grant, so whoever asked a question can't
        move its money. The grant comes before the post, whose signals check it.
        """
        owner = User.objects.get_community_account()
        document = ResearchhubUnifiedDocument.objects.create(
            document_type=QUESTION, status=document_status
        )
        grant = Grant.objects.create(
            kind=kind,
            created_by=owner,
            unified_document=document,
            amount=0,
            description=text or title,
            status=Grant.OPEN,
        )
        ResearchhubPost.objects.create(
            created_by=author,
            document_type=QUESTION,
            title=title,
            slug=slug,
            renderable_text=text,
            unified_document=document,
        )
        self._funding_pools.create_pool_for_grant(grant)
        return grant

    @transaction.atomic
    def create_pool(
        self, *, slug: str, name: str, opens_on: date, closes_on: date, **fields
    ) -> TopicPool:
        """Create a topic pool with its first round open."""
        if closes_on <= opens_on:
            raise ValueError("The round must close after it opens")
        grant = self.create_pot(
            kind=Grant.Kind.TOPIC_POOL,
            title=f"{name} funding pool",
            text=fields.get("about", ""),
            slug=slug,
            author=User.objects.get_community_account(),
        )
        pool = TopicPool.objects.create(slug=slug, name=name, grant=grant, **fields)
        PoolRound.objects.create(
            topic_pool=pool,
            number=1,
            opens_on=opens_on,
            closes_on=closes_on,
            status=PoolRound.Status.OPEN,
        )
        return pool
