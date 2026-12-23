"""Services for funding and grant overview dashboard metrics."""

from django.core.exceptions import ObjectDoesNotExist

from organizations.models import NonprofitOrg
from purchase.models import Grant, GrantApplication
from purchase.related_models.rsc_exchange_rate_model import RscExchangeRate
from purchase.services.overview_mixin import OverviewMixin
from purchase.utils import get_funded_fundraise_ids
from researchhub_document.related_models.researchhub_post_model import ResearchhubPost
from user.models import User


class FundingOverviewService(OverviewMixin):
    """Funding portfolio dashboard metrics for funders."""

    def get_funding_overview(self, user: User) -> dict:
        """Return funding overview metrics for a given user."""
        funded_fundraise_ids = list(get_funded_fundraise_ids(user.id))

        return {
            "matched_funds": self._matched_contributions_breakdown(
                user.id, funded_fundraise_ids
            ),
            "distributed_funds": self._merge_currency_breakdowns(
                self._user_contributions_breakdown(user.id, funded_fundraise_ids),
                self._user_pool_contributions_breakdown(user.id),
            ),
            "supported_proposals": self._supported_proposals(
                user.id, funded_fundraise_ids
            ),
            "supported_grants": self._supported_grants(user.id),
            "supported_nonprofits": self._supported_nonprofits(funded_fundraise_ids),
        }

    def _supported_proposals(
        self, user_id: int, funded_fundraise_ids: list[int]
    ) -> list[dict]:
        """Proposals (preregistration posts) the funder contributed to, with amounts."""
        if not funded_fundraise_ids:
            return []

        contributions = self._per_fundraise_user_contributions(
            user_id, funded_fundraise_ids
        )

        posts = (
            ResearchhubPost.objects.filter(
                unified_document__fundraises__id__in=funded_fundraise_ids,
            )
            .select_related("unified_document", "created_by__author_profile")
            .prefetch_related("unified_document__fundraises")
            .distinct()
        )

        results = []
        zero = {"rsc": 0.0, "rsc_usd_snapshot": 0.0, "usd": 0.0}
        for post in posts:
            fundraise = self._first_prefetched(post.unified_document.fundraises)
            entry = self._serialize_proposal(post)
            entry["funded_amount"] = (
                contributions.get(fundraise.id, zero) if fundraise else zero
            )
            results.append(entry)

        return results

    def _supported_grants(self, user_id: int) -> list[dict]:
        """Grant/RFP posts whose funding pools the user contributed to."""
        contributions = self._per_pool_user_contributions(user_id)
        if not contributions:
            return []

        pool_ids = list(contributions.keys())
        posts = (
            ResearchhubPost.objects.filter(
                unified_document__grants__funding_pool__id__in=pool_ids,
                unified_document__grants__kind=Grant.Kind.RFP,
            )
            .select_related("unified_document", "created_by__author_profile")
            .prefetch_related("unified_document__grants__funding_pool")
            .distinct()
        )

        results = []
        zero = {"rsc": 0.0, "rsc_usd_snapshot": 0.0, "usd": 0.0}
        for post in posts:
            grant = self._first_prefetched(post.unified_document.grants)
            pool = None
            if grant is not None:
                try:
                    pool = grant.funding_pool
                except ObjectDoesNotExist:
                    pool = None
            entry = self._serialize_proposal(post)
            entry["organization"] = (grant.organization or "") if grant else ""
            entry["funded_amount"] = contributions.get(pool.id, zero) if pool else zero
            results.append(entry)

        return results

    @staticmethod
    def _first_prefetched(related_manager):
        """Return the first related object without busting prefetch_related."""
        return next(iter(related_manager.all()), None)

    @staticmethod
    def _supported_nonprofits(funded_fundraise_ids: list[int]) -> list[dict]:
        """Distinct nonprofits linked to fundraises the funder has contributed to."""
        if not funded_fundraise_ids:
            return []

        orgs = (
            NonprofitOrg.objects.filter(
                fundraise_links__fundraise_id__in=funded_fundraise_ids,
            )
            .distinct()
            .order_by("name", "id")
        )
        return [
            FundingOverviewService._serialize_supported_nonprofit(org) for org in orgs
        ]

    @staticmethod
    def _serialize_supported_nonprofit(org: NonprofitOrg) -> dict:
        return {
            "id": org.id,
            "name": org.name,
            "ein": org.ein or "",
            "endaoment_org_id": org.endaoment_org_id or "",
        }

    def _serialize_proposal(self, post: ResearchhubPost) -> dict:
        creator = post.created_by
        author = getattr(creator, "author_profile", None) if creator else None

        return {
            "unified_document": {
                "id": post.unified_document_id,
                "title": post.title,
                "slug": post.slug,
            },
            "id": post.id,
            "image_url": post.get_image_url(),
            "created_by": (
                {
                    "id": creator.id,
                    "author_profile": self._serialize_author_profile(author),
                }
                if creator
                else None
            ),
        }

    @staticmethod
    def _serialize_author_profile(author) -> dict:
        if not author:
            return {"id": None, "first_name": "", "last_name": "", "profile_image": ""}

        profile_image = ""
        if author.profile_image:
            try:
                profile_image = author.profile_image.url
            except ValueError:
                profile_image = str(author.profile_image)

        return {
            "id": author.id,
            "first_name": author.first_name,
            "last_name": author.last_name,
            "profile_image": profile_image,
        }


class GrantOverviewService(OverviewMixin):
    """Service for calculating grant-specific dashboard metrics."""

    def get_grant_overview(self, user: User, grant: Grant) -> dict:
        """Return metrics for a specific grant."""
        applications = GrantApplication.objects.filter(grant=grant)
        fundraise_ids = list(
            applications.exclude(
                preregistration_post__unified_document__fundraises__id__isnull=True
            )
            .values_list(
                "preregistration_post__unified_document__fundraises__id", flat=True
            )
            .distinct()
        )
        user_funded_ids = get_funded_fundraise_ids(user.id)
        funded_fundraise_ids = list(set(fundraise_ids) & user_funded_ids)

        exchange_rate = RscExchangeRate.get_latest()

        return {
            "budget_used_usd": round(
                self._user_contributions_usd(user.id, fundraise_ids, exchange_rate), 2
            ),
            "budget_total_usd": float(grant.amount),
            "matched_funding_usd": round(
                self._matched_contributions_usd(
                    user.id, funded_fundraise_ids, exchange_rate
                ),
                2,
            ),
            "total_proposals": applications.count(),
            "proposals_funded": len(funded_fundraise_ids),
        }
