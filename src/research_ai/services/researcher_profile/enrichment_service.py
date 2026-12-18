"""Generate research context for an account's current OpenAlex selection."""

from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from research_ai.models import ResearcherProfileEnrichment
from research_ai.services.agent.errors import BudgetExceededError
from research_ai.services.researcher_profile.agent import run_profile_agent
from research_ai.services.usage_budget import (
    UsageLimitExceededError,
    check_spend_admission,
    resolve_ai_tier,
)
from user.models import ResearcherProfile
from user.services.researcher_profile_service import ResearcherProfileService

REFRESH_INTERVAL = timedelta(days=30)
RETRY_INTERVAL = timedelta(hours=6)


class EnrichmentService:
    def __init__(self, client=None):
        self.profiles = ResearcherProfileService(client)

    def refresh(self, pk):
        # Claim once, without holding locks over OpenAlex and model requests.
        # Failed or lost jobs retain the last good profile until the next sweep.
        now = timezone.now()
        claim = now + RETRY_INTERVAL
        rows = ResearcherProfileEnrichment.objects.filter(pk=pk)
        if not rows.filter(refresh_at__lte=now).update(refresh_at=claim):
            return
        claimed = rows.filter(refresh_at=claim)
        row = claimed.select_related("researcher_profile__user").first()
        if not row:
            return
        selection = row.researcher_profile
        if resolve_ai_tier(selection.user).name == "blocked":
            claimed.update(refresh_at=now + timedelta(days=1))
            return
        # A spent budget keeps the claim, so the build waits for the retry.
        try:
            check_spend_admission(selection.user)
        except UsageLimitExceededError:
            return
        stored = selection.openalex_author_ids
        # Merged-away records come back as the records they were merged into.
        authors = self.profiles.fetch_authors(stored)
        identifiers = [author["openalex_author_id"] for author in authors]
        try:
            profile = run_profile_agent(
                selected_authors=authors,
                oa_client=self.profiles.client,
                budget_user=selection.user,
            )
        except BudgetExceededError:
            return
        if profile["resolution"].get("openalex_author_ids") != identifiers:
            return
        if row.profile.get("works") and not profile["works"]:
            return
        with transaction.atomic():
            # Match the save path's lock order. Switching or disconnecting the
            # account cancels the claim, including a switch away and back.
            current = ResearcherProfile.objects.filter(
                pk=pk, openalex_author_ids=stored
            )
            if not current.select_for_update().exists():
                return
            if claimed.update(profile=profile, refresh_at=now + REFRESH_INTERVAL):
                # A queryset update records merged IDs without a new refresh.
                current.update(openalex_author_ids=identifiers, authors=authors)
