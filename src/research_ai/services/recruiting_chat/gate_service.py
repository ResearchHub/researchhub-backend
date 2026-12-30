"""Who may use Scientist Finder.

Recruiters are ordinary ResearchHub accounts: any account whose Research AI
tier is not ``blocked`` may use the tool, with nothing to fill in first.
``access`` reports it as ``READY`` or ``UNAVAILABLE``;
``RecruitingChatPermission`` is the one caller that turns it into a decision,
for REST and WebSocket alike.
"""

from collections.abc import Callable
from dataclasses import dataclass

from research_ai.services.usage_budget import resolve_ai_tier

READY = "ready"
UNAVAILABLE = "unavailable"

# The refusal code the REST API returns with a 403 (``code`` in the body).
UNAVAILABLE_CODE = "recruiting_unavailable"
UNAVAILABLE_DETAIL = "Scientist Finder is not available for this account."


@dataclass(frozen=True)
class RecruitingAccess:
    """Where a user stands with Scientist Finder."""

    status: str

    @property
    def allowed(self) -> bool:
        return self.status == READY

    def refusal(self) -> dict[str, str] | None:
        """The 403 body for a refused user, or ``None`` when allowed."""
        if self.allowed:
            return None
        return {"detail": UNAVAILABLE_DETAIL, "code": UNAVAILABLE_CODE}


class RecruitingGateService:
    """Decide recruiting access; ``tier_resolver`` maps a user to their
    Research AI tier policy."""

    def __init__(self, *, tier_resolver: Callable = resolve_ai_tier):
        self._resolve_tier = tier_resolver

    def may_use(self, user) -> bool:
        return self._resolve_tier(user).name != "blocked"

    def access(self, user) -> RecruitingAccess:
        return RecruitingAccess(READY if self.may_use(user) else UNAVAILABLE)
