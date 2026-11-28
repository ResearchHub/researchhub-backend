from datetime import UTC, datetime, timedelta
from threading import Event, Thread
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import close_old_connections
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from research_ai.models import (
    AgentConversation,
    AgentExecution,
    Expert,
    ExpertSearch,
    LLMUsageEvent,
    ProposalDraft,
    SearchExpert,
)
from research_ai.services.agent import AgentService, ProviderError, Toolset
from research_ai.services.agent.model_catalog import ModelOption
from research_ai.services.agent.types import (
    AssistantTurn,
    Message,
    StopReason,
    TextBlock,
    TextStreamDelta,
    TurnUsage,
)
from research_ai.services.usage_budget import (
    AgentLoopBudgetRecorder,
    BudgetExceededError,
    BudgetStatus,
    ModelNotAllowedError,
    TierPolicy,
    UsageLimitExceededError,
    UsageWorkInProgressError,
    atomic_turn_admission,
    budget_status,
    check_platform_admission,
    check_spend_admission,
    check_turn_admission,
    record,
    resolve_ai_tier,
)
from research_ai.services.usage_budget import service as usage_budget_service
from research_ai.services.usage_budget.config import (
    COVER_IMAGE_FEATURE,
    PLATFORM_DAILY_BUDGET_MICROUSD,
    PLATFORM_DAILY_BUDGET_PER_USER_MICROUSD,
    PLATFORM_TIER,
)
from research_ai.services.usage_budget.service import ensure_platform_budget_available
from research_ai.tests.agent.test_loop import FakeProvider, _build_text_turn
from user.tests.helpers import create_hub_editor, create_random_authenticated_user


class TierResolutionTests(TestCase):
    def setUp(self):
        self.user = create_random_authenticated_user("budget-tier")

    def test_blocked_precedes_all_other_tiers(self):
        # Arrange
        self.user.is_staff = True
        self.user.probable_spammer = True
        self.user.save(update_fields=["is_staff", "probable_spammer"])

        # Act / Assert
        self.assertEqual(resolve_ai_tier(self.user).name, "blocked")

    def test_inactive_and_removed_users_are_blocked(self):
        # Arrange / Act / Assert
        self.user.is_active = False
        self.assertEqual(resolve_ai_tier(self.user).name, "blocked")

        self.user.is_active = True
        self.user.is_removed = True
        self.assertEqual(resolve_ai_tier(self.user).name, "blocked")

    def test_staff_and_moderators_are_privileged(self):
        # Arrange / Act / Assert
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.assertEqual(resolve_ai_tier(self.user).name, "privileged")

        self.user.is_staff = False
        self.user.moderator = True
        self.user.save(update_fields=["is_staff", "moderator"])
        self.assertEqual(resolve_ai_tier(self.user).name, "privileged")

    def test_hub_editors_are_privileged(self):
        # Arrange
        editor, _hub = create_hub_editor("budget-editor", "Budget Editor Hub")

        # Act / Assert
        policy = resolve_ai_tier(editor)
        self.assertEqual(policy.name, "privileged")
        self.assertEqual(policy.daily_budget_microusd, 100_000_000)

    def test_registered_experts_receive_invited_tier(self):
        # Arrange
        Expert.objects.create(email="invitee@example.com", registered_user=self.user)

        # Act / Assert
        policy = resolve_ai_tier(self.user)
        self.assertEqual(policy.name, "invited")
        self.assertEqual(policy.daily_budget_microusd, 10_000_000)

    def test_privileged_role_precedes_invited_tier(self):
        # Arrange
        Expert.objects.create(email="staff@example.com", registered_user=self.user)
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])

        # Act / Assert
        self.assertEqual(resolve_ai_tier(self.user).name, "privileged")


@override_settings(OPENROUTER_API_KEY="or-test")
class UsageBudgetTests(TestCase):
    MODEL = "openrouter:deepseek/deepseek-v4-flash-0731"

    def setUp(self):
        self.user = create_random_authenticated_user("budget-usage")

    def test_record_prices_and_status_aggregates_usage(self):
        # Act
        event = record(
            self.user,
            "notebook_chat",
            "openrouter",
            "deepseek/deepseek-v4-pro-0813",
            TurnUsage(input_tokens=1_000, output_tokens=500),
        )
        status = budget_status(self.user)

        # Assert
        self.assertEqual(event.cost_microusd, 1_650)
        self.assertEqual(status.spent_today_microusd, 1_650)
        self.assertEqual(status.turns_used, 1)
        self.assertEqual(status.remaining_microusd, 998_350)
        self.assertEqual(
            status.as_dict()["credits"],
            {"daily_limit": "1000", "used": "1.65", "remaining": "998.35"},
        )

    def test_dollar_only_usage_spends_the_budget_without_taking_turns(self):
        # Act
        record(
            self.user,
            COVER_IMAGE_FEATURE,
            "openrouter",
            "openai/gpt-image-2.5-sunburst",
            TurnUsage(provider_cost_microusd=120_000),
        )
        status = budget_status(self.user)

        # Assert
        self.assertEqual(status.spent_today_microusd, 120_000)
        self.assertEqual(status.turns_used, 0)

    def test_spend_admission_ignores_the_turn_cap_but_not_the_budget(self):
        # Arrange
        capped = BudgetStatus(
            tier="default",
            daily_budget_microusd=1_000_000,
            spent_today_microusd=0,
            turns_used=10,
            turn_cap=10,
            resets_at=timezone.now(),
        )
        spent = BudgetStatus(
            tier="default",
            daily_budget_microusd=1_000_000,
            spent_today_microusd=1_000_000,
            turns_used=0,
            turn_cap=10,
            resets_at=timezone.now(),
        )

        # Act / Assert
        with patch.object(usage_budget_service, "budget_status", return_value=capped):
            check_spend_admission(self.user)
        with (
            patch.object(usage_budget_service, "budget_status", return_value=spent),
            self.assertRaises(UsageLimitExceededError),
        ):
            check_spend_admission(self.user)

    def test_admission_allows_many_cheap_calls_for_each_tier(self):
        # Arrange: exceed even the former privileged-tier cap for little cost.
        LLMUsageEvent.objects.bulk_create(
            [
                LLMUsageEvent(
                    user=self.user,
                    feature="notebook_chat",
                    provider="openrouter",
                    model="deepseek/deepseek-v4-flash-0731",
                    cost_microusd=1,
                )
                for _ in range(2001)
            ]
        )
        for tier in ("default", "invited", "privileged"):
            with self.subTest(tier=tier):
                # Arrange
                if tier == "invited":
                    Expert.objects.create(
                        email=self.user.email, registered_user=self.user
                    )
                elif tier == "privileged":
                    self.user.moderator = True
                    self.user.save(update_fields=["moderator"])

                # Act
                status = check_turn_admission(
                    self.user, self.MODEL, effort="none", thinking="disabled"
                )

                # Assert
                self.assertEqual(status.tier, tier)
                self.assertEqual(status.turns_used, 2001)
                self.assertIsNone(status.turn_cap)
                self.assertFalse(status.exhausted)

    def test_admission_rejects_exhausted_budget_without_turn_cap(self):
        # Arrange
        LLMUsageEvent.objects.create(
            user=self.user,
            feature="notebook_chat",
            provider="openrouter",
            model="deepseek/deepseek-v4-flash-0731",
            cost_microusd=1_000_000,
        )

        # Act / Assert
        with self.assertRaises(UsageLimitExceededError) as raised:
            check_turn_admission(
                self.user, self.MODEL, effort="none", thinking="disabled"
            )
        self.assertIsNone(raised.exception.status.turn_cap)
        self.assertEqual(raised.exception.status.remaining_microusd, 0)

    def _spend_default_pool(self, user):
        return record(
            user,
            "notebook_chat",
            "openrouter",
            "deepseek/deepseek-v4-flash-0731",
            TurnUsage(provider_cost_microusd=1_000_000_000),
        )

    def test_spent_default_pool_blocks_only_default_tier_users(self):
        # Arrange: another default-tier user spends the whole shared pool.
        self._spend_default_pool(create_random_authenticated_user("budget-pool"))
        invited = create_random_authenticated_user("budget-pool-invited")
        Expert.objects.create(email=invited.email, registered_user=invited)

        # Act / Assert
        with self.assertRaises(UsageLimitExceededError) as raised:
            check_turn_admission(
                self.user, self.MODEL, effort="none", thinking="disabled"
            )
        self.assertEqual(raised.exception.status.spent_today_microusd, 0)
        self.assertEqual(raised.exception.status.remaining_microusd, 0)
        self.assertFalse(check_turn_admission(invited, self.MODEL).exhausted)

    def test_other_tiers_spend_stays_out_of_the_default_pool(self):
        # Arrange: an invited user spends as much as the default pool holds.
        invited = create_random_authenticated_user("budget-pool-invited")
        Expert.objects.create(email=invited.email, registered_user=invited)
        self._spend_default_pool(invited)

        # Act
        status = check_turn_admission(
            self.user, self.MODEL, effort="none", thinking="disabled"
        )

        # Assert
        self.assertFalse(status.exhausted)
        self.assertEqual(status.remaining_microusd, 1_000_000)

    def test_default_tier_rejects_locked_model(self):
        with self.assertRaisesRegex(ValueError, "not allowed"):
            check_turn_admission(
                self.user,
                "openrouter:openai/gpt-6-sol",
            )


@override_settings(OPENROUTER_API_KEY="or-test")
class AgentLoopBudgetRecorderTests(TestCase):
    def setUp(self):
        self.user = create_random_authenticated_user("loop-budget")

    def test_records_provider_usage_without_double_counting_assistant_message(self):
        # Arrange
        recorder = AgentLoopBudgetRecorder(
            user=self.user,
            feature="notebook_chat",
            provider="openrouter",
            model_id="deepseek/deepseek-v4-pro-0813",
        )
        turn = AssistantTurn(
            text_blocks=[TextBlock(text="done")],
            tool_calls=[],
            stop_reason=StopReason.END_TURN,
            usage=TurnUsage(input_tokens=100, output_tokens=50),
        )

        # Act
        recorder.record_usage(turn.usage)
        recorder.record_message(
            Message(role="assistant", content=[TextBlock(text="done")]),
            turn=turn,
        )

        # Assert
        event = LLMUsageEvent.objects.get()
        self.assertEqual(event.user, self.user)
        self.assertEqual(event.feature, "notebook_chat")
        self.assertEqual(event.input_tokens, 100)
        self.assertEqual(LLMUsageEvent.objects.count(), 1)

    def test_usage_from_another_model_is_charged_to_that_model(self):
        # Arrange
        recorder = AgentLoopBudgetRecorder(
            user=self.user,
            feature="notebook_chat",
            provider="claude_platform",
            model_id="claude-opus-5-5",
        )

        # Act
        recorder.record_usage(
            TurnUsage(input_tokens=100, model_ref="openrouter:moonshotai/kimi-k3")
        )

        # Assert
        event = LLMUsageEvent.objects.get()
        self.assertEqual(event.provider, "openrouter")
        self.assertEqual(event.model, "moonshotai/kimi-k3")

    def test_pre_spend_guard_reloads_a_soft_deleted_user(self):
        # Arrange: keep the stale instance a running job would hold while a
        # separate request changes the authoritative database row.
        get_user_model().all_objects.filter(pk=self.user.pk).update(
            is_active=False,
            is_removed=True,
        )
        recorder = AgentLoopBudgetRecorder(
            user=self.user,
            feature="notebook_chat",
            provider="openrouter",
            model_id="deepseek/deepseek-v4-pro-0813",
        )

        # Act / Assert
        with self.assertRaisesMessage(BudgetExceededError, "access is blocked"):
            recorder.before_model_call()

    def test_usage_is_charged_to_the_tier_the_call_was_checked_under(self):
        # Arrange: a running job still holds the user as a moderator after the
        # role is revoked.
        self.user.moderator = True
        self.user.save(update_fields=["moderator"])
        get_user_model().objects.filter(pk=self.user.pk).update(moderator=False)
        recorder = AgentLoopBudgetRecorder(
            user=self.user,
            feature="notebook_chat",
            provider="openrouter",
            model_id="deepseek/deepseek-v4-pro-0813",
        )

        # Act
        recorder.before_model_call()
        recorder.record_usage(TurnUsage(input_tokens=100, output_tokens=50))

        # Assert
        self.assertEqual(LLMUsageEvent.objects.get().tier, "default")

    def _execution(self, *, status, expires_at):
        conversation = AgentConversation.objects.create(
            user=self.user,
            workflow="notebook_chat",
        )
        return AgentExecution.objects.create(
            conversation=conversation,
            status=status,
            attempt=1,
            usage_reservation_expires_at=expires_at,
        )

    def _recorder(self, execution):
        return AgentLoopBudgetRecorder(
            user=self.user,
            feature="notebook_chat",
            provider="openrouter",
            model_id="deepseek/deepseek-v4-pro-0813",
            execution=execution,
        )

    def test_before_model_call_renews_an_active_worker_lease(self):
        # Arrange
        old_expiry = timezone.now() + timedelta(minutes=1)
        execution = self._execution(
            status=AgentExecution.Status.RUNNING,
            expires_at=old_expiry,
        )

        # Act
        self._recorder(execution).before_model_call()

        # Assert
        execution.refresh_from_db()
        self.assertGreater(execution.usage_reservation_expires_at, old_expiry)

    def test_discarded_attempt_is_charged_before_retry_admission(self):
        # Arrange: prior usage leaves one microdollar in the daily budget.
        LLMUsageEvent.objects.create(
            user=self.user,
            feature="notebook_chat",
            provider="openrouter",
            model="deepseek/deepseek-v4-pro-0813",
            cost_microusd=999_999,
        )
        execution = self._execution(
            status=AgentExecution.Status.RUNNING,
            expires_at=timezone.now() + timedelta(minutes=1),
        )
        recorder = self._recorder(execution)

        # Act: the completed first attempt consumes the remaining budget before the
        # provider asks whether it may make its internal retry.
        recorder.record_usage(TurnUsage(input_tokens=10, output_tokens=2))

        # Assert
        with self.assertRaises(BudgetExceededError):
            recorder.before_model_call()
        self.assertEqual(LLMUsageEvent.objects.filter(user=self.user).count(), 2)

    def test_stream_activity_leaves_the_lease_to_the_heartbeat(self):
        # Arrange: liveness is the worker heartbeat's job, so a burst of stream
        # events must not stand in for one.
        old_expiry = timezone.now() + timedelta(minutes=1)
        execution = self._execution(
            status=AgentExecution.Status.RUNNING,
            expires_at=old_expiry,
        )

        # Act
        self._recorder(execution).record_stream_event(
            1, TextStreamDelta(block_index=0, text="still running")
        )

        # Assert
        execution.refresh_from_db()
        self.assertEqual(execution.usage_reservation_expires_at, old_expiry)

    def test_cancelled_owner_cannot_start_another_model_call(self):
        # Arrange
        execution = self._execution(
            status=AgentExecution.Status.CANCELLED,
            expires_at=timezone.now() + timedelta(hours=1),
        )

        # Act / Assert
        with self.assertRaises(InterruptedError):
            self._recorder(execution).before_model_call()


class PlatformPaidUsageTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="platform-paid", email="platform-paid@example.com"
        )

    def _spend(self, cost_microusd, *, user=None, tier=PLATFORM_TIER):
        return LLMUsageEvent.objects.create(
            user=user or self.user,
            feature="researcher_profile",
            tier=tier,
            cost_microusd=cost_microusd,
        )

    def _other_user(self):
        return get_user_model().objects.create_user(
            username="other", email="other@example.com"
        )

    def test_platform_spend_takes_nothing_from_the_user_or_their_tier_pool(self):
        # Arrange
        before = budget_status(self.user)
        self._spend(PLATFORM_DAILY_BUDGET_MICROUSD)
        # Act
        after = budget_status(self.user)
        # Assert
        self.assertEqual(after.spent_today_microusd, 0)
        self.assertEqual(after.turns_used, 0)
        self.assertEqual(after.pool_remaining_microusd, before.pool_remaining_microusd)
        self.assertFalse(after.exhausted)

    def test_user_spend_takes_nothing_from_the_platform(self):
        # Arrange
        self._spend(PLATFORM_DAILY_BUDGET_MICROUSD, tier="default")
        # Act & Assert
        self.assertIsNone(check_platform_admission(self.user))

    def test_total_cap_refuses_admission_and_stops_work_under_way(self):
        # Arrange: another user's builds used up the platform's day.
        self._spend(PLATFORM_DAILY_BUDGET_MICROUSD, user=self._other_user())
        # Act & Assert
        with self.assertRaises(BudgetExceededError):
            check_platform_admission(self.user)
        with self.assertRaises(BudgetExceededError):
            ensure_platform_budget_available(self.user)

    def test_per_user_cap_refuses_new_work_but_not_work_under_way(self):
        # Arrange
        self._spend(PLATFORM_DAILY_BUDGET_PER_USER_MICROUSD)
        # Act & Assert
        with self.assertRaises(BudgetExceededError):
            check_platform_admission(self.user)
        self.assertEqual(ensure_platform_budget_available(self.user), PLATFORM_TIER)
        self.assertIsNone(check_platform_admission(self._other_user()))

    def test_caps_reset_daily(self):
        # Arrange
        event = self._spend(PLATFORM_DAILY_BUDGET_MICROUSD)
        LLMUsageEvent.objects.filter(pk=event.pk).update(
            created_date=timezone.now() - timedelta(days=1)
        )
        # Act & Assert
        self.assertIsNone(check_platform_admission(self.user))

    def test_blocked_user_gets_no_platform_paid_work(self):
        # Arrange
        self.user.is_suspended = True
        self.user.save(update_fields=["is_suspended"])
        # Act & Assert
        with self.assertRaises(BudgetExceededError):
            check_platform_admission(self.user)


class AtomicAdmissionTests(TransactionTestCase):
    def setUp(self):
        self.user = create_random_authenticated_user("budget-concurrent")

    def _execution(self, *, status=AgentExecution.Status.PENDING, user=None, **kwargs):
        conversation = AgentConversation.objects.create(
            user=user or self.user, workflow="notebook_chat"
        )
        return AgentExecution.objects.create(
            conversation=conversation, status=status, attempt=1, **kwargs
        )

    def test_five_jobs_are_admitted_and_the_sixth_is_rejected(self):
        # Arrange / Act
        for _ in range(5):
            with atomic_turn_admission(self.user):
                self._execution()

        # Assert
        with (
            self.assertRaisesMessage(UsageWorkInProgressError, "At most 5"),
            atomic_turn_admission(self.user),
        ):
            self._execution()
        self.assertEqual(AgentExecution.objects.count(), 5)

    def test_other_users_jobs_do_not_consume_slots(self):
        # Arrange
        other = create_random_authenticated_user("budget-other")
        for _ in range(5):
            self._execution(user=other)

        # Act / Assert
        with atomic_turn_admission(self.user):
            self._execution()

    def test_terminal_jobs_do_not_consume_slots(self):
        # Arrange
        for _ in range(4):
            self._execution()
        for execution_status in (
            AgentExecution.Status.SUCCEEDED,
            AgentExecution.Status.FAILED,
            AgentExecution.Status.INTERRUPTED,
            AgentExecution.Status.CANCELLED,
        ):
            self._execution(status=execution_status)

        # Act / Assert
        with atomic_turn_admission(self.user):
            self._execution()

    def test_proposal_and_its_trace_consume_only_one_slot(self):
        # Arrange
        for _ in range(3):
            self._execution()
        trace = self._execution(status=AgentExecution.Status.RUNNING)
        search = ExpertSearch.objects.create(created_by=self.user, query="enzymes")
        expert = SearchExpert.objects.create(
            expert_search=search,
            expert=Expert.objects.create(email="slots@example.edu"),
        )
        ProposalDraft.objects.create(
            created_by=self.user,
            search_expert=expert,
            agent_conversation=trace.conversation,
            status=ProposalDraft.Status.PROCESSING,
        )

        # Act: three chats and one traced draft leave one slot.
        with atomic_turn_admission(self.user):
            self._execution()

        # Assert: the draft also counts towards the shared limit.
        with (
            self.assertRaises(UsageWorkInProgressError),
            atomic_turn_admission(self.user),
        ):
            pass

    def test_exhausted_budget_rejects_a_job_even_with_free_slots(self):
        # Arrange
        self._execution()
        LLMUsageEvent.objects.create(
            user=self.user,
            feature="notebook_chat",
            provider="openrouter",
            model="deepseek/deepseek-v4-flash-0731",
            cost_microusd=1_000_000,
        )

        # Act / Assert
        with (
            self.assertRaises(UsageLimitExceededError),
            atomic_turn_admission(self.user),
        ):
            pass

    def test_concurrent_jobs_cannot_both_take_the_last_slot(self):
        # Arrange
        for _ in range(4):
            self._execution()
        first_created = Event()
        second_started = Event()
        allow_first_commit = Event()
        errors = []
        admissions = []

        def admit_first():
            close_old_connections()
            user = get_user_model().objects.get(pk=self.user.pk)
            try:
                with atomic_turn_admission(user):
                    conversation = AgentConversation.objects.create(
                        user=user,
                        workflow="notebook_chat",
                    )
                    AgentExecution.objects.create(
                        conversation=conversation,
                        status=AgentExecution.Status.PENDING,
                        attempt=1,
                    )
                    first_created.set()
                    allow_first_commit.wait(timeout=10)
            except Exception as error:  # noqa: BLE001 - asserted in main thread
                errors.append(error)
            finally:
                close_old_connections()

        def admit_second():
            first_created.wait(timeout=10)
            close_old_connections()
            user = get_user_model().objects.get(pk=self.user.pk)
            second_started.set()
            try:
                with atomic_turn_admission(user):
                    admissions.append("second")
            except Exception as error:  # noqa: BLE001 - asserted in main thread
                errors.append(error)
            finally:
                close_old_connections()

        first = Thread(target=admit_first)
        second = Thread(target=admit_second)

        # Act
        first.start()
        self.assertTrue(first_created.wait(timeout=10))
        second.start()
        self.assertTrue(second_started.wait(timeout=10))
        allow_first_commit.set()
        first.join(timeout=10)
        second.join(timeout=10)

        # Assert
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(admissions, [])
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], UsageWorkInProgressError)

    def test_cancelled_call_blocks_admission_until_its_reservation_is_released(self):
        # Arrange: cancellation is visible immediately, but the provider call
        # that was already in flight has not returned to its worker yet.
        for _ in range(4):
            self._execution()
        conversation = AgentConversation.objects.create(
            user=self.user,
            workflow="notebook_chat",
        )
        execution = AgentExecution.objects.create(
            conversation=conversation,
            status=AgentExecution.Status.CANCELLED,
            attempt=1,
            usage_reservation_expires_at=timezone.now() + timedelta(hours=1),
        )

        # Act & Assert
        with (
            self.assertRaises(UsageWorkInProgressError),
            atomic_turn_admission(self.user),
        ):
            pass

        # The worker releases the separate reservation after the call returns.
        execution.usage_reservation_expires_at = None
        execution.save(update_fields=["usage_reservation_expires_at"])
        with atomic_turn_admission(self.user):
            pass

    def test_expired_cancelled_call_does_not_block_admission(self):
        # Arrange: the worker died and stopped renewing this lease.
        for _ in range(4):
            self._execution()
        conversation = AgentConversation.objects.create(
            user=self.user,
            workflow="notebook_chat",
        )
        AgentExecution.objects.create(
            conversation=conversation,
            status=AgentExecution.Status.CANCELLED,
            attempt=1,
            usage_reservation_expires_at=timezone.now() - timedelta(seconds=1),
        )

        # Act / Assert
        with atomic_turn_admission(self.user):
            pass


class RequiredModelPricingTests(SimpleTestCase):
    def setUp(self):
        self.policy = TierPolicy("privileged", None, None, None, None)
        self.unpriced_model = "bedrock:us.anthropic.claude-opus-5"

    def test_unlimited_tier_cannot_submit_an_unpriced_model(self):
        # Arrange / Act / Assert
        with (
            patch.object(
                usage_budget_service, "resolve_ai_tier", return_value=self.policy
            ),
            self.assertRaisesMessage(ModelNotAllowedError, "no reviewed pricing"),
        ):
            check_turn_admission(object(), self.unpriced_model)

    @override_settings(RESEARCH_AI_GENERATOR_PROVIDER="bedrock")
    def test_unlimited_tier_default_falls_back_to_a_priced_model(self):
        # Arrange / Act
        default = usage_budget_service.resolve_default_model(self.policy)

        # Assert
        self.assertEqual(default, "claude_platform:claude-opus-5-5")

    def test_no_priced_model_prevents_default_selection(self):
        # Arrange / Act / Assert
        with (
            patch.object(
                usage_budget_service,
                "available_models",
                return_value=[ModelOption(self.unpriced_model, "Unpriced")],
            ),
            self.assertRaisesMessage(ModelNotAllowedError, "No configured model"),
        ):
            usage_budget_service.resolve_default_model(self.policy)

    def test_unpriced_execution_is_stopped_before_provider_call(self):
        # Arrange: no user or admission check is needed to enforce pricing.
        provider = FakeProvider([_build_text_turn("Must not run")])
        recorder = AgentLoopBudgetRecorder(
            user=None,
            feature="notebook_chat",
            provider="bedrock",
            model_id="us.anthropic.claude-opus-5",
        )
        agent = AgentService(provider=provider, max_iterations=None).create_agent(
            Toolset([]), system_prompt="Test", recorder=recorder
        )

        # Act
        with self.assertRaisesMessage(ProviderError, "no reviewed pricing") as raised:
            agent.run("Hello")

        # Assert
        self.assertEqual(provider.calls, [])
        self.assertFalse(raised.exception.retryable)


class CreditBudgetStatusTests(SimpleTestCase):
    def test_credit_meter_preserves_unlimited_and_exhausted_budgets(self):
        # Arrange
        cases = [
            (None, None, None),
            (250_000, "250", "0"),
        ]

        # Act / Assert
        for budget, limit, remaining in cases:
            with self.subTest(budget=budget):
                meter = BudgetStatus(
                    tier="default",
                    daily_budget_microusd=budget,
                    spent_today_microusd=300_001,
                    turns_used=12,
                    turn_cap=None,
                    resets_at=datetime(2026, 9, 5, tzinfo=UTC),
                ).as_dict()["credits"]
                self.assertEqual(
                    meter,
                    {"daily_limit": limit, "used": "300.001", "remaining": remaining},
                )


class UsageBudgetAPITests(TestCase):
    def setUp(self):
        self.user = create_random_authenticated_user("budget-api")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_status_endpoint_returns_meter_shape(self):
        # Act
        response = self.client.get("/api/research_ai/usage-budget/")

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            sorted(response.json()),
            [
                "credits",
                "daily_budget",
                "remaining",
                "resets_at",
                "spent_today",
                "tier",
                "turn_cap",
                "turns_used",
            ],
        )
        self.assertEqual(response.json()["tier"], "default")
        self.assertEqual(
            response.json()["credits"],
            {"daily_limit": "1000", "used": "0", "remaining": "1000"},
        )
