from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import BasePermission

from utils.permissions import AuthorizationBasedPermission


class ResearchAIPermission(AuthorizationBasedPermission):
    """
    Placeholder permission for legacy Research AI features.

    Budgeted features use ``ResearchAIBudgetPermission`` so changing the
    notebook/proposal rollout does not alter Expert Finder authorization.
    """

    message = "Not allowed to use Research AI features."

    def has_permission(self, request, view):
        return self.is_authorized(request, view, obj=None)

    def is_authorized(self, request, view, obj):
        if not request.user.is_authenticated:
            return False
        return self._can_use_research_ai(request.user)

    def _can_use_research_ai(self, user):
        return True


class ResearchAIBudgetPermission(AuthorizationBasedPermission):
    """Allow users whose resolved Research AI tier is not blocked."""

    message = "Not allowed to use Research AI features."

    def is_authorized(self, request, view, obj):
        return self._can_use_research_ai(request.user)

    def has_permission(self, request, view):
        return self._can_use_research_ai(request.user)

    def _can_use_research_ai(self, user):
        from research_ai.services.usage_budget import resolve_ai_tier

        return resolve_ai_tier(user).name != "blocked"


class RecruitingChatPermission(AuthorizationBasedPermission):
    """Who may use ResearchHub Recruiting -- the one place that decides it.

    A user may if they may onboard and have onboarded
    (``RecruiterOnboardingService.access``). The REST views and the WebSocket
    consumer both ask it. A refused REST request gets a 403 whose body carries
    ``code``: ``recruiting_onboarding_required`` (may onboard, has not) or
    ``recruiting_unavailable`` (may not onboard). Unauthenticated requests are
    left to ``IsAuthenticated``, which runs first.
    """

    message = "Not allowed to use ResearchHub Recruiting."

    def is_authorized(self, request, view, obj):
        return self._check(request.user)

    def has_permission(self, request, view):
        return self._check(request.user)

    @staticmethod
    def access(user):
        from research_ai.services.recruiting_chat.onboarding_service import (
            RecruiterOnboardingService,
        )

        return RecruiterOnboardingService().access(user)

    @classmethod
    def allows(cls, user) -> bool:
        return cls.access(user).allowed

    @classmethod
    def _check(cls, user) -> bool:
        if not getattr(user, "is_authenticated", False):
            return False
        refusal = cls.access(user).refusal()
        if refusal is not None:
            raise PermissionDenied(refusal)
        return True


class RecruitingOnboardingPermission(BasePermission):
    """Who may onboard to ResearchHub Recruiting.

    A refused request gets a 403 with ``code: recruiting_unavailable``.
    """

    def has_permission(self, request, view):
        from research_ai.services.recruiting_chat.onboarding_service import (
            UNAVAILABLE_CODE,
            UNAVAILABLE_DETAIL,
            RecruiterOnboardingService,
        )

        if not getattr(request.user, "is_authenticated", False):
            return False
        if not RecruiterOnboardingService().may_onboard(request.user):
            raise PermissionDenied(
                {"detail": UNAVAILABLE_DETAIL, "code": UNAVAILABLE_CODE}
            )
        return True


class RecruitingPassPermission(BasePermission):
    """Who may use the paid recruiting features: extended accounts.

    Runs after ``RecruitingChatPermission``. A refused request gets a 403 with
    ``code: recruiting_pass_required``.
    """

    def has_permission(self, request, view):
        from research_ai.services.recruiting_chat.pass_service import (
            PASS_REQUIRED_CODE,
            PASS_REQUIRED_DETAIL,
            RecruitingPassService,
        )

        if not getattr(request.user, "is_authenticated", False):
            return False
        if not RecruitingPassService().is_extended(request.user):
            raise PermissionDenied(
                {"detail": PASS_REQUIRED_DETAIL, "code": PASS_REQUIRED_CODE}
            )
        return True
