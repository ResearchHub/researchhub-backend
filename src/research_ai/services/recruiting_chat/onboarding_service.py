"""Recruiter onboarding: who may use Scientist Finder.

Recruiters are ordinary ResearchHub accounts. Each passes once through the
onboarding screen (company, what they hire for, acceptance of the terms),
which creates the account's ``RecruiterProfile``, the recruiter mark.

- **May onboard**: any account whose Research AI tier is not ``blocked``.
- **Access to the tool** = may onboard AND has onboarded. ``access`` reports
  it as one of ``READY``, ``NEEDS_ONBOARDING`` or ``UNAVAILABLE``;
  ``RecruitingChatPermission`` is the one caller that turns it into a
  decision, for REST and WebSocket alike.

The terms accepted for now are ResearchHub's Terms of Service, recorded as
``TERMS_VERSION`` with the time of acceptance, so a later recruiting-specific
text can require re-acceptance by comparing versions.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from django.utils import timezone

from research_ai.models import RecruiterProfile
from research_ai.services.usage_budget import resolve_ai_tier

TERMS_VERSION = "tos-2026-11"

READY = "ready"
NEEDS_ONBOARDING = "needs_onboarding"
UNAVAILABLE = "unavailable"

# Refusal codes the REST API returns with a 403 (``code`` in the body).
ONBOARDING_REQUIRED_CODE = "recruiting_onboarding_required"
UNAVAILABLE_CODE = "recruiting_unavailable"

ONBOARDING_REQUIRED_DETAIL = "Complete recruiter onboarding to use Scientist Finder."
UNAVAILABLE_DETAIL = "Scientist Finder is not available for this account."


class RecruitingUnavailableError(PermissionError):
    """The user may not onboard to Scientist Finder."""

    code = UNAVAILABLE_CODE

    def __init__(self, message: str = UNAVAILABLE_DETAIL):
        super().__init__(message)


@dataclass(frozen=True)
class RecruitingAccess:
    """Where a user stands with Scientist Finder.

    ``profile`` is set only when ``status`` is ``READY``.
    """

    status: str
    profile: RecruiterProfile | None = None

    @property
    def allowed(self) -> bool:
        return self.status == READY

    def refusal(self) -> dict[str, str] | None:
        """The 403 body for a refused user, or ``None`` when allowed."""
        if self.status == NEEDS_ONBOARDING:
            return {
                "detail": ONBOARDING_REQUIRED_DETAIL,
                "code": ONBOARDING_REQUIRED_CODE,
            }
        if self.status == UNAVAILABLE:
            return {"detail": UNAVAILABLE_DETAIL, "code": UNAVAILABLE_CODE}
        return None


class RecruiterOnboardingService:
    """Decide recruiting access and record onboarding.

    ``tier_resolver`` maps a user to their Research AI tier policy;
    ``clock`` stamps the terms acceptance.
    """

    def __init__(
        self,
        *,
        tier_resolver: Callable = resolve_ai_tier,
        clock: Callable[[], datetime] = timezone.now,
    ):
        self._resolve_tier = tier_resolver
        self._now = clock

    def may_onboard(self, user) -> bool:
        """Whether ``user`` may onboard (and, once onboarded, use the tool)."""
        return self._resolve_tier(user).name != "blocked"

    def get_profile(self, user) -> RecruiterProfile | None:
        if not getattr(user, "pk", None):
            return None
        return RecruiterProfile.objects.filter(user=user).first()

    def access(self, user) -> RecruitingAccess:
        """``user``'s access status; the profile is withheld unless ready."""
        if not self.may_onboard(user):
            return RecruitingAccess(UNAVAILABLE)
        profile = self.get_profile(user)
        if profile is None:
            return RecruitingAccess(NEEDS_ONBOARDING)
        return RecruitingAccess(READY, profile)

    def onboard(
        self, user, *, company: str, hiring_focus: str
    ) -> tuple[RecruitingAccess, bool]:
        """Create ``user``'s recruiter profile, recording terms acceptance.

        The caller has the user accept ``TERMS_VERSION`` first. Onboarding
        again updates ``company`` and ``hiring_focus`` and leaves the original
        acceptance record alone. Returns the new access and whether the
        profile was created; raises ``RecruitingUnavailableError`` when the
        user may not onboard.
        """
        if not self.may_onboard(user):
            raise RecruitingUnavailableError
        fields = {"company": company.strip(), "hiring_focus": hiring_focus.strip()}
        profile, created = RecruiterProfile.objects.update_or_create(
            user=user,
            defaults=fields,
            create_defaults={
                **fields,
                "terms_version": TERMS_VERSION,
                "terms_accepted_at": self._now(),
            },
        )
        return RecruitingAccess(READY, profile), created
