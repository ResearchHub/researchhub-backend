from django.utils import timezone

from research_ai.models import RecruiterProfile
from research_ai.services.recruiting_chat.onboarding_service import TERMS_VERSION


def onboard_recruiter(
    user,
    *,
    company="Company Placeholder",
    hiring_focus="Protein chemists",
):
    """Give ``user`` the recruiter mark, as completing onboarding would."""
    return RecruiterProfile.objects.create(
        user=user,
        company=company,
        hiring_focus=hiring_focus,
        terms_version=TERMS_VERSION,
        terms_accepted_at=timezone.now(),
    )
