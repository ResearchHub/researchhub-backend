"""Tier resolution, accounting, and admission for Research AI spend."""

import logging
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal

from django.core.cache import cache
from django.db import transaction
from django.db.models import BigIntegerField, Count, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from research_ai.models import (
    AgentExecution,
    Expert,
    LLMUsageEvent,
    ProposalDraft,
    RecruitingPass,
)
from research_ai.services.agent.errors import BudgetExceededError
from research_ai.services.agent.model_capabilities import EFFORT_LEVELS
from research_ai.services.agent.model_catalog import (
    available_models,
    supported_model_refs,
)
from research_ai.services.agent.model_pricing import cost_microusd, model_pricing
from research_ai.services.agent.providers.registry import (
    generator_model_ref,
    split_model_ref,
)
from research_ai.services.agent.types import TurnUsage
from research_ai.services.credit_service import credits_from_microusd
from research_ai.services.usage_budget.config import (
    BUDGETS_ENFORCED,
    DOLLAR_ONLY_FEATURES,
    MAX_IN_FLIGHT_JOBS_PER_USER,
    PLATFORM_DAILY_BUDGET_MICROUSD,
    PLATFORM_DAILY_BUDGET_PER_USER_MICROUSD,
    PLATFORM_TIER,
    TierPolicy,
    tier_policies,
)
from user.constants.gatekeeper_constants import RESEARCH_AI_INVITED
from user.related_models.gatekeeper_model import Gatekeeper

logger = logging.getLogger(__name__)

# Summing a whole tier's day is too heavy to repeat before every model call.
POOL_SPEND_CACHE_SECONDS = 30


class ModelNotAllowedError(ValueError):
    code = "model_not_allowed"


class UsageLimitExceededError(RuntimeError):
    code = "usage_limit_exceeded"

    def __init__(self, status: BudgetStatus):
        super().__init__("Daily Research AI usage limit exceeded")
        self.status = status


class UsageWorkInProgressError(RuntimeError):
    code = "usage_work_in_progress"


@dataclass(frozen=True)
class BudgetStatus:
    tier: str
    daily_budget_microusd: int | None
    spent_today_microusd: int
    turns_used: int
    turn_cap: int | None
    resets_at: datetime
    # What is left of the budget the tier's users share; None without one.
    pool_remaining_microusd: int | None = None

    @property
    def remaining_microusd(self) -> int | None:
        if self.daily_budget_microusd is None:
            return None
        remaining = max(0, self.daily_budget_microusd - self.spent_today_microusd)
        if self.pool_remaining_microusd is not None:
            remaining = min(remaining, self.pool_remaining_microusd)
        return remaining

    @property
    def exhausted(self) -> bool:
        cap_hit = self.turn_cap is not None and self.turns_used >= self.turn_cap
        return self.spend_exhausted or cap_hit

    @property
    def spend_exhausted(self) -> bool:
        """The dollar budget, the user's own or the tier's shared one, is spent."""
        budget_hit = (
            self.daily_budget_microusd is not None
            and self.spent_today_microusd >= self.daily_budget_microusd
        )
        pool_hit = (
            self.pool_remaining_microusd is not None
            and self.pool_remaining_microusd <= 0
        )
        return budget_hit or pool_hit

    @staticmethod
    def _usd(value: int | None) -> str | None:
        if value is None:
            return None
        return format(Decimal(value) / Decimal(1000000), "f")

    def as_dict(self) -> dict:
        return {
            "tier": self.tier,
            "daily_budget": self._usd(self.daily_budget_microusd),
            "spent_today": self._usd(self.spent_today_microusd),
            "remaining": self._usd(self.remaining_microusd),
            "turns_used": self.turns_used,
            "turn_cap": self.turn_cap,
            "resets_at": self.resets_at.isoformat().replace("+00:00", "Z"),
            "credits": {
                "daily_limit": credits_from_microusd(self.daily_budget_microusd),
                "used": credits_from_microusd(self.spent_today_microusd),
                "remaining": credits_from_microusd(self.remaining_microusd),
            },
        }


def resolve_ai_tier(user) -> TierPolicy:
    policies = tier_policies()
    if (
        user is None
        or not getattr(user, "is_authenticated", False)
        or not getattr(user, "is_active", False)
        or getattr(user, "is_removed", False)
        or getattr(user, "is_suspended", False)
        or getattr(user, "probable_spammer", False)
    ):
        return policies["blocked"]
    elevated_role = getattr(user, "is_moderator_or_editor", None)
    if getattr(user, "is_staff", False) or (
        callable(elevated_role) and elevated_role()
    ):
        return policies["privileged"]
    if getattr(user, "pk", None) and (
        Expert.objects.filter(registered_user=user).exists()
        or has_manual_invited_grant(user)
        or RecruitingPass.objects.filter(user=user).active().exists()
    ):
        return policies["invited"]
    return policies["default"]


def has_manual_invited_grant(user) -> bool:
    return Gatekeeper.objects.filter(user=user, type=RESEARCH_AI_INVITED).exists()


def grant_invited_tier(user) -> None:
    """Put ``user`` on the invited tier by hand."""
    Gatekeeper.objects.get_or_create(
        user=user, type=RESEARCH_AI_INVITED, defaults={"email": user.email}
    )


def revoke_invited_tier(user) -> None:
    """Remove a manual grant; a registered expert stays on the invited tier."""
    Gatekeeper.objects.filter(user=user, type=RESEARCH_AI_INVITED).delete()


def _utc_window(now: datetime | None = None) -> tuple[datetime, datetime]:
    now = now or timezone.now()
    utc_now = now.astimezone(UTC)
    start = datetime.combine(utc_now.date(), time.min, tzinfo=UTC)
    return start, start + timedelta(days=1)


def _pool_remaining_microusd(
    policy: TierPolicy, start: datetime, reset: datetime
) -> int | None:
    """Return what is left today of the budget ``policy``'s users share."""
    budget = policy.pool_daily_budget_microusd
    if budget is None:
        return None
    key = f"research_ai:pool_spend:{policy.name}:{start:%Y-%m-%d}"
    spent = cache.get(key)
    if spent is None:
        spent = LLMUsageEvent.objects.filter(
            tier=policy.name, created_date__gte=start, created_date__lt=reset
        ).aggregate(
            spent=Coalesce(Sum("cost_microusd"), 0, output_field=BigIntegerField())
        )["spent"]
        cache.set(key, spent, POOL_SPEND_CACHE_SECONDS)
        if spent >= budget:
            logger.warning(
                "Research AI %s tier spent its shared daily budget: %s of %s microusd",
                policy.name,
                spent,
                budget,
            )
    return max(0, budget - spent)


def budget_status(user, *, now: datetime | None = None) -> BudgetStatus:
    policy = resolve_ai_tier(user)
    start, reset = _utc_window(now)
    usage = LLMUsageEvent.objects.filter(
        ~Q(tier=PLATFORM_TIER),
        user=user,
        created_date__gte=start,
        created_date__lt=reset,
    ).aggregate(
        spent=Coalesce(Sum("cost_microusd"), 0, output_field=BigIntegerField()),
        turns=Count("id", filter=~Q(feature__in=DOLLAR_ONLY_FEATURES)),
    )
    return BudgetStatus(
        tier=policy.name,
        daily_budget_microusd=policy.daily_budget_microusd,
        spent_today_microusd=int(usage["spent"] or 0),
        turns_used=int(usage["turns"] or 0),
        turn_cap=policy.daily_turn_cap,
        resets_at=reset,
        pool_remaining_microusd=_pool_remaining_microusd(policy, start, reset),
    )


def _validate_model(policy: TierPolicy, model_ref: str) -> None:
    if policy.name == "blocked":
        raise ModelNotAllowedError("Research AI access is blocked")
    if (
        policy.allowed_model_refs is not None
        and model_ref not in policy.allowed_model_refs
    ):
        raise ModelNotAllowedError(
            f"model {model_ref!r} is not allowed for tier {policy.name!r}"
        )
    provider, model_id = split_model_ref(model_ref)
    if model_pricing(provider, model_id or "") is None:
        raise ModelNotAllowedError(f"model {model_ref!r} has no reviewed pricing")
    if model_ref not in supported_model_refs():
        raise ModelNotAllowedError(f"model {model_ref!r} is not configured")


def resolve_default_model(policy: TierPolicy) -> str:
    """Choose a configured, priced model allowed by ``policy``."""
    candidates = []
    for option in available_models():
        entitled = (
            policy.allowed_model_refs is None or option.ref in policy.allowed_model_refs
        )
        provider, model_id = split_model_ref(option.ref)
        priced = model_pricing(provider, model_id or "") is not None
        if entitled and priced:
            candidates.append(option.ref)

    preferred = policy.default_model_ref or generator_model_ref()
    if preferred in candidates:
        return preferred
    if candidates:
        return candidates[0]
    raise ModelNotAllowedError(
        f"No configured model is available for tier {policy.name!r}"
    )


def effective_generation_options(
    policy: TierPolicy,
    *,
    effort: str | None,
    thinking: str | None,
) -> tuple[str | None, str | None]:
    """Apply tier defaults and reject controls above its ceiling."""
    if policy.max_effort is not None:
        maximum = EFFORT_LEVELS.index(policy.max_effort)
        effective_effort = effort if effort is not None else policy.max_effort
        if (
            effective_effort not in EFFORT_LEVELS
            or EFFORT_LEVELS.index(effective_effort) > maximum
        ):
            raise ModelNotAllowedError(
                f"effort {effective_effort!r} is not allowed for tier {policy.name!r}"
            )
        effort = effective_effort
    if policy.allowed_thinking_modes is not None:
        thinking = (
            thinking if thinking is not None else policy.allowed_thinking_modes[0]
        )
        if thinking not in policy.allowed_thinking_modes:
            raise ModelNotAllowedError(
                f"thinking {thinking!r} is not allowed for tier {policy.name!r}"
            )
    return effort, thinking


def check_turn_admission(
    user,
    model_ref: str,
    *,
    effort: str | None = None,
    thinking: str | None = None,
) -> BudgetStatus:
    policy = resolve_ai_tier(user)
    _validate_model(policy, model_ref)
    effective_generation_options(policy, effort=effort, thinking=thinking)
    status = budget_status(user)
    if BUDGETS_ENFORCED and status.exhausted:
        raise UsageLimitExceededError(status)
    return status


def check_budget_admission(user) -> BudgetStatus:
    """Check only the dollar/turn counters for a fixed-model feature."""
    status = budget_status(user)
    if BUDGETS_ENFORCED and status.exhausted:
        raise UsageLimitExceededError(status)
    return status


def check_spend_admission(user) -> BudgetStatus:
    """Check only the dollar budgets, for a feature whose usage takes no turns."""
    status = budget_status(user)
    if BUDGETS_ENFORCED and status.spend_exhausted:
        raise UsageLimitExceededError(status)
    return status


def _in_flight_job_count(user) -> int:
    """Count top-level jobs, including cancelled calls still holding a lease."""
    now = timezone.now()
    return (
        AgentExecution.objects.filter(
            conversation__user=user,
            # A proposal's trace belongs to the draft counted below.
            conversation__proposal_draft__isnull=True,
        )
        .filter(
            Q(
                status__in=[
                    AgentExecution.Status.PENDING,
                    AgentExecution.Status.RUNNING,
                ]
            )
            | Q(
                status=AgentExecution.Status.CANCELLED,
                usage_reservation_expires_at__gt=now,
            )
        )
        .count()
        + ProposalDraft.objects.filter(
            created_by=user,
        )
        .filter(
            Q(
                status__in=[
                    ProposalDraft.Status.PENDING,
                    ProposalDraft.Status.PROCESSING,
                ]
            )
            | Q(
                status=ProposalDraft.Status.CANCELLED,
                usage_reservation_expires_at__gt=now,
            )
        )
        .count()
    )


@contextmanager
def atomic_turn_admission(
    user,
    model_ref: str | None = None,
    *,
    effort: str | None = None,
    thinking: str | None = None,
):
    """Atomically reserve one in-flight budgeted job for ``user``.

    The caller must create its pending execution or draft before leaving
    this context. That row is the reservation observed by the next admission.
    The user row lock serializes admission so simultaneous requests cannot
    exceed the job limit. Soft budget enforcement can overshoot by the
    provider calls already in flight across the admitted jobs; a tier's
    shared budget is also read from a cache up to
    ``POOL_SPEND_CACHE_SECONDS`` old.
    """
    with transaction.atomic():
        locked_user = type(user)._default_manager.select_for_update().get(pk=user.pk)
        policy = resolve_ai_tier(locked_user)
        if (
            BUDGETS_ENFORCED
            and policy.is_budgeted
            and _in_flight_job_count(locked_user) >= MAX_IN_FLIGHT_JOBS_PER_USER
        ):
            raise UsageWorkInProgressError(
                f"At most {MAX_IN_FLIGHT_JOBS_PER_USER} Research AI requests "
                "can be in progress at once"
            )
        status = (
            check_turn_admission(
                locked_user,
                model_ref,
                effort=effort,
                thinking=thinking,
            )
            if model_ref is not None
            else check_budget_admission(locked_user)
        )
        yield status


def record(
    user,
    feature: str,
    provider: str,
    model_id: str,
    usage: TurnUsage,
    *,
    execution=None,
    tier: str | None = None,
) -> LLMUsageEvent:
    return LLMUsageEvent.objects.create(
        user=user,
        feature=feature,
        tier=tier if tier is not None else resolve_ai_tier(user).name,
        provider=provider,
        model=model_id,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_read_tokens=usage.cache_read_tokens,
        cache_write_tokens=usage.cache_write_tokens,
        web_search_requests=usage.web_search_requests,
        cost_microusd=cost_microusd(provider, model_id, usage),
        execution=execution,
    )


def ensure_budget_available(user) -> str:
    """Between-call guard used by budget-aware modern agent-loop recorders.

    Returns the tier the call was checked under, read from a reloaded user.
    """
    user = _reload_user(user)
    policy = _unblocked_policy(user)
    if not policy.is_budgeted or not BUDGETS_ENFORCED:
        return policy.name
    status = budget_status(user)
    if status.exhausted:
        raise BudgetExceededError("Daily Research AI usage limit exceeded")
    return policy.name


def check_platform_admission(user) -> None:
    """Admit new platform-paid work for ``user``, or raise.

    The per-user allowance is checked only here, so work already under way is
    not cut off, and paid for, without a result.
    """
    ensure_platform_budget_available(user)
    if (
        BUDGETS_ENFORCED
        and _platform_spent_microusd(user=user)
        >= PLATFORM_DAILY_BUDGET_PER_USER_MICROUSD
    ):
        raise BudgetExceededError("Daily platform AI allowance for this user is spent")


def ensure_platform_budget_available(user) -> str:
    """Between-call guard for platform-paid work; returns the tier to record."""
    _unblocked_policy(_reload_user(user))
    if BUDGETS_ENFORCED and (
        _platform_spent_microusd() >= PLATFORM_DAILY_BUDGET_MICROUSD
    ):
        logger.warning("Research AI platform daily budget is spent")
        raise BudgetExceededError("Daily platform AI budget is spent")
    return PLATFORM_TIER


def _platform_spent_microusd(**filters) -> int:
    start, reset = _utc_window()
    return LLMUsageEvent.objects.filter(
        tier=PLATFORM_TIER, created_date__gte=start, created_date__lt=reset, **filters
    ).aggregate(
        spent=Coalesce(Sum("cost_microusd"), 0, output_field=BigIntegerField())
    )["spent"]


def _reload_user(user):
    user_id = getattr(user, "pk", None)
    if user_id is None:
        return user
    manager = getattr(type(user), "all_objects", type(user)._default_manager)
    return manager.filter(pk=user_id).first()


def _unblocked_policy(user) -> TierPolicy:
    policy = resolve_ai_tier(user)
    if policy.name == "blocked":
        raise BudgetExceededError("Research AI access is blocked")
    return policy
