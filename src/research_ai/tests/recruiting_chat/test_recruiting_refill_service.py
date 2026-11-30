"""When a filter change starts a refill job, and how the job ends."""

import logging
from datetime import timedelta
from unittest.mock import Mock, patch

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from research_ai.models import (
    AgentConversationMessage,
    AgentExecution,
    LLMUsageEvent,
    RecruitingList,
    RecruitingPass,
    RecruitingRefillJob,
)
from research_ai.services.agent_persistence import AgentConversationBusyError
from research_ai.services.recruiting_chat import refill_state
from research_ai.services.recruiting_chat.list_service import (
    REFILL_CUT_SHORT,
    UNREAD_CHANGE_ERROR,
)
from research_ai.services.recruiting_chat.list_tools import (
    SET_LIST,
    RecruitingListToolset,
)
from research_ai.services.recruiting_chat.refill_service import (
    FAILED_LINE,
    MAX_JOBS_AT_ONCE,
    MAX_JOBS_PER_HOUR,
    SHORT_LINE,
    UPDATED_LINE,
    RecruitingRefillService,
)
from research_ai.services.recruiting_chat.service import RecruitingChatService
from research_ai.services.usage_budget import (
    UsageLimitExceededError,
    budget_status,
    grant_invited_tier,
)
from research_ai.services.usage_budget.config import RECRUITING_REFILL_FEATURE
from research_ai.tests.agent.persistence_test_helpers import (
    FakeProvider,
    text_turn,
)
from research_ai.tests.recruiting_chat.refill_helpers import (
    ADMISSION,
    BRIEF,
    FRANCE,
    GERMANY,
    GERMANY_OR_US,
    JOB_DELAY,
    NO_FILTERS,
    SPEND,
    TURN_DELAY,
    FakeModel,
    FakePeople,
    RefillTestCase,
    budget_spent,
    make_user,
)
from research_ai.tests.recruiting_chat.test_recruiting_list_filters import located

IDLE = {"status": "idle", "can_retry": False}
RUNNING = {"status": "running", "can_retry": False}
FAILED = {"status": "failed", "can_retry": True}
SKIPPED = {"status": "idle", "can_retry": True}
NOTE = "[Server note, not from the recruiter:"


class ApplyTests(RefillTestCase):
    def test_apply_hides_writes_its_line_and_starts_a_job_instead_of_a_turn(self):
        # Arrange
        version = self.list.version

        # Act
        refill = self.apply(GERMANY)

        # Assert
        self.assertEqual(refill, "job_started")
        self.assertEqual(self.listed(), ["A2", "A4"])
        self.job_delay.assert_called_once_with(self.job().id)
        self.turn_delay.assert_not_called()
        self.assertFalse(AgentExecution.objects.exists())
        message = AgentConversationMessage.objects.latest("sequence")
        self.assertEqual(
            (message.role, message.content), ("USER", "Filters changed: Germany")
        )
        self.assertEqual(self.list.filter_line_sequences, [message.sequence])
        self.assertEqual(self.state(), RUNNING)
        self.assertGreater(self.list.version, version)

    def test_filters_refilled_before_need_no_job(self):
        # Arrange: the agent filled the list with no filter set.
        self.apply(GERMANY)
        self.run_job((2, "DE"))

        # Act
        back = self.apply(NO_FILTERS)
        again = self.apply(GERMANY)

        # Assert
        self.assertEqual((back, again), ("not_needed", "not_needed"))
        self.assertEqual(self.jobs(), 1)
        self.assertEqual(self.state(), IDLE)
        self.assertEqual(self.lines(), [SHORT_LINE])

    def test_the_same_filters_in_another_order_count_as_refilled(self):
        # Arrange
        self.apply(GERMANY.replace(countries=("DE", "FR")))
        self.run_job()
        self.apply(FRANCE)

        # Act
        refill = self.apply(GERMANY.replace(countries=("FR", "DE")))

        # Assert
        self.assertEqual(refill, "not_needed")

    def test_filters_refilled_before_a_message_need_a_job(self):
        # Arrange
        self.apply(GERMANY)
        self.run_job()
        self.type("Only lab heads please")

        # Act / Assert
        self.assertEqual(self.apply(NO_FILTERS), "job_started")

    def test_a_refill_since_the_message_settles_no_earlier_one(self):
        # Arrange: Germany was refilled before the message, France after it.
        self.apply(GERMANY)
        self.run_job()
        self.type("Only lab heads please")
        self.apply(FRANCE)
        self.run_job()

        # Act
        refills = [self.apply(GERMANY), self.apply(FRANCE)]

        # Assert
        self.assertEqual(refills, ["job_started", "not_needed"])

    def test_removing_someone_by_hand_is_no_message(self):
        # Arrange
        self.apply(GERMANY)
        self.run_job()
        self.lists.remove_person(self.conversation, "A2")

        # Act / Assert
        self.assertEqual(self.apply(NO_FILTERS), "not_needed")
        self.assertEqual(self.listed(), ["A1", "A3", "A4"])

    def test_a_job_that_failed_or_was_replaced_refilled_nothing(self):
        # Arrange
        self.apply(GERMANY)
        self.run_job(oa_client=FakePeople(fail=True))
        self.apply(FRANCE)

        # Act: neither Germany nor France was refilled.
        refills = [self.apply(GERMANY), self.apply(FRANCE)]

        # Assert
        self.assertEqual(refills, ["job_started", "job_started"])

    def test_narrowing_needs_no_job_while_the_list_has_as_many_as_wanted(self):
        # Arrange
        self.list_wants(2)

        # Act
        refill = self.apply(GERMANY)

        # Assert
        self.assertEqual(refill, "not_needed")
        self.assertEqual(self.listed(), ["A2", "A4"])
        self.assertEqual(self.lines(), [])
        self.assertEqual(self.state(), IDLE)

    def test_narrowing_below_the_number_wanted_needs_a_job(self):
        # Arrange
        self.list_wants(3)

        # Act / Assert
        self.assertEqual(self.apply(GERMANY), "job_started")

    def test_widening_needs_a_job_however_long_the_list(self):
        # Arrange
        self.list_wants(1)
        self.apply(GERMANY)

        # Act / Assert
        self.assertEqual(self.apply(GERMANY_OR_US), "job_started")

    def test_narrowing_a_widening_that_was_never_refilled_needs_a_job(self):
        # Arrange: the widening's job does not get to run.
        self.list_wants(1)
        self.apply(GERMANY)
        self.apply(GERMANY_OR_US)

        # Act
        refill = self.apply(GERMANY_OR_US.replace(sectors=("academia",)))

        # Assert
        self.assertEqual(refill, "job_started")

    def list_wants(self, wanted):
        RecruitingList.objects.update(people_wanted=wanted)

    def test_people_come_back_whatever_becomes_of_the_refill(self):
        # Arrange
        self.apply(GERMANY)
        self.run_job()
        cases = {
            "not_needed": lambda: self.apply(NO_FILTERS),
            "skipped_budget": lambda: self.apply_without_budget(GERMANY_OR_US),
        }
        for expected, apply in cases.items():
            with self.subTest(refill=expected):
                # Act
                refill = apply()

                # Assert
                self.assertEqual(refill, expected)
                self.assertEqual(self.listed(), ["A1", "A2", "A3", "A4"])
                self.apply(GERMANY)

    def apply_without_budget(self, filters):
        with patch(SPEND, side_effect=budget_spent()):
            return self.apply(filters)

    def test_a_running_turn_refuses_apply_before_anything_changes(self):
        # Arrange
        self.send()
        version = self.list.version

        # Act / Assert
        with self.assertRaises(AgentConversationBusyError):
            self.apply(GERMANY)
        self.assertEqual(self.jobs(), 0)
        self.assertEqual(self.list.version, version)
        self.assertEqual(self.list.filters, {})

    def test_a_job_the_broker_refuses_has_failed(self):
        # Arrange
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

        # Act
        with (
            patch(JOB_DELAY, side_effect=OSError("broker down")),
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = self.service.update_filters(self.conversation, GERMANY.as_dict())

        # Assert
        self.assertEqual(result["refill"], "job_started")
        self.assertEqual(self.state(), FAILED)
        self.assertEqual(self.lines(), [FAILED_LINE])


class FallbackTests(RefillTestCase):
    """Searches a job has nothing to work from for, and the setting."""

    def assert_turn(self, refill):
        self.assertEqual(refill, "started")
        execution = AgentExecution.objects.get()
        self.turn_delay.assert_called_once_with(execution.id)
        self.assertEqual(self.list.filter_line_sequences, [2])
        self.assertEqual(execution.trigger_message.sequence, 2)
        self.job_delay.assert_not_called()
        self.assertEqual(self.jobs(), 0)
        self.assertEqual(self.state(), IDLE)

    def test_a_search_without_a_brief_gets_a_turn(self):
        # Arrange
        RecruitingList.objects.update(brief="")

        # Act / Assert
        self.assert_turn(self.apply(GERMANY))

    def test_a_search_without_searches_gets_a_turn(self):
        # Arrange
        self.lists.save_searches(self.conversation, [])

        # Act / Assert
        self.assert_turn(self.apply(GERMANY))

    def test_a_search_without_a_brief_gets_a_turn_even_to_narrow(self):
        # Arrange
        RecruitingList.objects.update(brief="", people_wanted=1)

        # Act / Assert
        self.assert_turn(self.apply(GERMANY))

    def test_with_the_setting_off_every_search_gets_a_turn(self):
        for mode in ("off", "", "anything", "true"):
            with (
                self.subTest(mode=mode),
                override_settings(RESEARCH_AI_RECRUITING_REFILL_JOB=mode),
            ):
                # Act
                refill = self.apply(GERMANY)

                # Assert
                self.assert_turn(refill)
                AgentExecution.objects.all().delete()
                AgentConversationMessage.objects.filter(sequence__gte=2).delete()
                self.conversation.refresh_from_db()
                self.conversation.next_chat_sequence = 2
                self.conversation.save()
                RecruitingList.objects.update(
                    filters=NO_FILTERS.as_dict(), filter_line_sequences=[]
                )

    @override_settings(RESEARCH_AI_RECRUITING_REFILL_JOB="off")
    def test_with_the_setting_off_a_spent_budget_offers_no_retry(self):
        # Act
        with patch(ADMISSION, side_effect=budget_spent()):
            refill = self.apply(GERMANY)

        # Assert
        self.assertEqual(refill, "skipped_budget")
        self.assertEqual(self.state(), IDLE)
        self.assertIsNone(self.list.refill_owed_attempt)

    def test_an_old_search_out_of_budget_offers_a_retry_that_starts_a_turn(self):
        # Arrange
        RecruitingList.objects.update(brief="")
        with patch(ADMISSION, side_effect=budget_spent()):
            refill = self.apply(GERMANY)
        offered = self.state()
        version = self.list.version

        # Act
        retried = self.retry()

        # Assert
        self.assertEqual(refill, "skipped_budget")
        self.assertGreater(self.list.version, version)
        self.assertEqual(offered, SKIPPED)
        self.assertEqual(retried, "started")
        execution = AgentExecution.objects.get()
        self.assertEqual(execution.trigger_message.content, "Filters changed: Germany")
        self.assertEqual(self.list.filter_line_sequences, [2, 3])
        self.assertEqual(self.state(), IDLE)

    def test_the_setting_decides_whose_lists_jobs_refill(self):
        # Arrange
        invited = make_user("invited")
        grant_invited_tier(invited)
        holder = make_user("holder")
        RecruitingPass.objects.create(
            user=holder,
            starts_at=timezone.now() - timedelta(days=1),
            expires_at=timezone.now() + timedelta(days=1),
        )
        users = [self.user, invited, holder, make_user("free")]
        cases = (
            ("off", [False, False, False, False]),
            ("privileged", [True, False, False, False]),
            ("extended", [True, True, True, False]),
        )
        for mode, expected in cases:
            with self.subTest(mode=mode):
                # Act
                with override_settings(RESEARCH_AI_RECRUITING_REFILL_JOB=mode):
                    enabled = [
                        RecruitingRefillService().is_enabled(user) for user in users
                    ]

                # Assert
                self.assertEqual(enabled, expected)

    def test_a_job_at_work_is_cancelled_when_the_setting_went_off(self):
        # Arrange
        self.apply(GERMANY)

        # Act
        with override_settings(RESEARCH_AI_RECRUITING_REFILL_JOB="off"):
            refill = self.apply(FRANCE)

        # Assert
        self.assertEqual(refill, "started")
        self.assertEqual(self.job().status, "cancelled")

    def test_the_settings_default_is_off(self):
        # Act / Assert
        self.assertFalse(
            RecruitingRefillService(mode="off").is_enabled(self.user),
        )
        from researchhub import settings as settings_module

        self.assertEqual(settings_module.RESEARCH_AI_RECRUITING_REFILL_JOB, "off")


class BudgetAndLimitTests(RefillTestCase):
    def test_a_spent_budget_skips_the_job_and_offers_a_retry(self):
        # Act
        with patch(SPEND, side_effect=budget_spent()):
            refill = self.apply(GERMANY)

        # Assert
        self.assertEqual(refill, "skipped_budget")
        self.assertEqual(self.jobs(), 0)
        self.assertEqual(self.lines(), [])
        self.assertEqual(self.listed(), ["A2", "A4"])
        self.assertEqual(self.state(), SKIPPED)

    def test_with_a_spent_budget_nobody_who_needs_a_recheck_comes_back(self):
        # Arrange
        self.apply(GERMANY)
        self.run_job()
        self.type("Only lab heads please")

        # Act
        with patch(SPEND, side_effect=budget_spent()):
            self.apply(NO_FILTERS)

        # Assert
        self.assertEqual(self.listed(), ["A2", "A4"])

    def test_spend_counts_without_a_turn_and_real_spend_skips_the_job(self):
        # Arrange
        LLMUsageEvent.objects.create(
            user=self.user,
            feature=RECRUITING_REFILL_FEATURE,
            tier="privileged",
            provider="openrouter",
            model="any",
            cost_microusd=10**12,
        )

        # Act
        status = budget_status(self.user)
        refill = self.apply(GERMANY)

        # Assert
        self.assertEqual(status.turns_used, 0)
        self.assertEqual(status.spent_today_microusd, 10**12)
        self.assertEqual(refill, "skipped_budget")

    def other_jobs(self, count, *, user=None, age=0, status="running"):
        """``count`` jobs on another of the user's searches."""
        conversation = RecruitingChatService().create_conversation(user or self.user)
        other = RecruitingList.objects.create(conversation=conversation)
        RecruitingRefillJob.objects.bulk_create(
            RecruitingRefillJob(
                recruiting_list=other,
                status=status,
                started_at=timezone.now() - timedelta(seconds=age),
            )
            for _ in range(count)
        )

    def test_an_account_has_at_most_three_jobs_at_once(self):
        # Arrange
        self.other_jobs(MAX_JOBS_AT_ONCE)

        # Act
        refill = self.apply(GERMANY)

        # Assert
        self.assertEqual(MAX_JOBS_AT_ONCE, 3)
        self.assertEqual(refill, "skipped_limit")
        self.assertEqual(self.jobs(), 0)
        self.assertEqual(self.state(), SKIPPED)
        self.assertEqual(self.listed(), ["A2", "A4"])

    def test_jobs_that_ended_or_ran_out_of_time_or_are_anothers_do_not_count(self):
        # Arrange
        self.other_jobs(MAX_JOBS_AT_ONCE, status="done")
        self.other_jobs(MAX_JOBS_AT_ONCE, age=60)
        self.other_jobs(MAX_JOBS_AT_ONCE, user=make_user("other", is_staff=True))

        # Act / Assert
        self.assertEqual(self.apply(GERMANY), "job_started")

    def test_the_job_a_change_replaces_does_not_count(self):
        # Arrange
        self.other_jobs(MAX_JOBS_AT_ONCE - 1)
        self.apply(GERMANY)

        # Act / Assert
        self.assertEqual(self.apply(FRANCE), "job_started")

    def test_an_account_starts_at_most_sixty_jobs_an_hour(self):
        # Arrange
        self.other_jobs(MAX_JOBS_PER_HOUR, status="cancelled", age=3590)

        # Act
        refused = self.apply(GERMANY)
        RecruitingRefillJob.objects.update(
            started_at=timezone.now() - timedelta(seconds=3601)
        )
        retried = self.retry()

        # Assert
        self.assertEqual(MAX_JOBS_PER_HOUR, 60)
        self.assertEqual((refused, retried), ("skipped_limit", "job_started"))

    def test_a_skipped_refill_replaces_the_job_at_work_all_the_same(self):
        # Arrange
        self.apply(GERMANY)

        # Act
        with patch(SPEND, side_effect=budget_spent()):
            self.apply(FRANCE)

        # Assert
        self.assertEqual(self.job().status, "cancelled")
        self.assertEqual(self.state(), SKIPPED)

    def test_starting_locks_the_account_before_the_list(self):
        # Arrange: a lock taken the other way round could deadlock with an
        # email lookup, which locks the account and then the list.
        with patch(JOB_DELAY), CaptureQueriesContext(connection) as queries:
            # Act
            self.service.update_filters(self.conversation, GERMANY.as_dict())

        # Assert
        locks = [q["sql"] for q in queries.captured_queries if "FOR UPDATE" in q["sql"]]
        order = [
            next(
                name
                for name, table in (
                    ("conversation", "research_ai_agent_conversation"),
                    ("list", "research_ai_recruiting_list"),
                    ("account", "user_user"),
                )
                if f'FROM "{table}"' in sql
            )
            for sql in locks
        ]
        self.assertLess(order.index("conversation"), order.index("account"))
        self.assertLess(order.index("account"), order.index("list"))


class CancelTests(RefillTestCase):
    def test_a_message_cancels_the_job_before_the_post_answers(self):
        # Arrange
        self.apply(GERMANY)
        version = self.list.version

        # Act
        self.send()

        # Assert
        self.assertEqual(self.job().status, "cancelled")
        self.assertIsNotNone(self.job().finished_at)
        self.assertGreater(self.list.version, version)
        self.assertEqual(self.state(), IDLE)
        self.assertEqual(self.lines(), [])

    def test_a_message_that_is_refused_leaves_the_job_at_work(self):
        # Arrange
        self.apply(GERMANY)

        # Act
        with (
            patch(ADMISSION, side_effect=budget_spent()),
            self.assertRaises(UsageLimitExceededError),
        ):
            self.send()

        # Assert
        self.assertEqual(self.job().status, "running")

    def test_a_change_replaces_the_job(self):
        # Arrange
        self.apply(GERMANY)
        first = self.job()

        # Act
        refill = self.apply(FRANCE)

        # Assert
        first.refresh_from_db()
        self.assertEqual(refill, "job_started")
        self.assertEqual(first.status, "cancelled")
        self.assertEqual(self.job().filters["countries"], ["FR"])
        self.assertEqual(self.state(), RUNNING)

    def test_a_change_that_needs_no_job_stops_the_one_at_work(self):
        # Arrange
        self.apply(GERMANY)

        # Act
        refill = self.apply(NO_FILTERS)

        # Assert
        self.assertEqual(refill, "not_needed")
        self.assertEqual(self.job().status, "cancelled")
        self.assertEqual(self.state(), IDLE)

    def test_deleting_the_chat_cancels_the_job(self):
        # Arrange
        self.apply(GERMANY)

        # Act
        self.service.delete_conversation(self.conversation)

        # Assert
        self.assertEqual(self.job().status, "cancelled")
        self.assertEqual(self.lines(), [])

    def test_a_cancelled_job_is_not_picked_up(self):
        # Arrange
        self.apply(GERMANY)
        job = self.job()
        self.send()

        # Act
        status = self.run_job((5, "DE"), model=FakeModel("A5"), job=job)

        # Assert
        self.assertEqual(status, "cancelled")
        self.assertEqual(self.model.materials, [])
        self.assertEqual(self.listed(), ["A2", "A4"])


class TakeoverTests(RefillTestCase):
    """The agent turn that took over from a cancelled job."""

    def setUp(self):
        super().setUp()
        self.apply(GERMANY)
        self.turn = self.send()

    def test_the_list_offers_a_retry_when_the_turn_does_not_go_through(self):
        for status in ("FAILED", "CANCELLED", "INTERRUPTED"):
            with self.subTest(status=status):
                # Act
                self.end_turn(self.turn, status)

                # Assert
                self.assertEqual(self.state(), SKIPPED)
                RecruitingList.objects.update(refill_owed_attempt=self.turn.attempt - 1)

    def test_the_page_hears_of_it_through_the_version(self):
        # Arrange: the page reads the list again only when the chat says so.
        before = self.service.representation(self.conversation)["list"]["version"]
        self.end_turn(self.turn, "FAILED")

        # Act
        after = self.service.representation(self.conversation)["list"]["version"]
        later = self.service.representation(self.conversation)["list"]["version"]

        # Assert
        self.assertGreater(after, before)
        self.assertEqual(later, after)

    def test_stopping_the_turn_offers_a_retry(self):
        # Act
        self.service.cancel_active_turn(self.conversation)

        # Assert
        self.assertEqual(self.state(), SKIPPED)

    def test_a_message_the_screen_rejects_offers_a_retry(self):
        # Act
        RecruitingChatService(
            provider=FakeProvider([]),
            oa_client=FakePeople(),
            web_search_client=Mock(configured=False),
            screening_service=Mock(rejects=Mock(return_value=True)),
        ).run_turn(self.turn.id)

        # Assert
        self.assertEqual(self.state(), SKIPPED)

    def test_a_turn_that_goes_through_has_taken_over(self):
        # Act
        self.end_turn(self.turn, "SUCCEEDED")

        # Assert
        self.assertEqual(self.state(), IDLE)
        self.assertIsNone(self.list.refill_owed_attempt)

    def test_a_later_turn_that_goes_through_takes_the_retry_away(self):
        # Arrange
        self.end_turn(self.turn, "FAILED")
        offered = self.state()
        second = self.send("Again please")
        meanwhile = self.state()

        # Act
        self.end_turn(second, "SUCCEEDED")

        # Assert
        self.assertEqual((offered, meanwhile), (SKIPPED, IDLE))
        self.assertEqual(self.state(), IDLE)

    def test_a_list_the_agent_revised_is_owed_nothing(self):
        # Arrange
        self.put(located(2))

        # Act
        self.end_turn(self.turn, "FAILED")

        # Assert
        self.assertEqual(self.state(), IDLE)

    def test_the_refill_is_owed_before_that_is_written_down_too(self):
        for status, owed in (
            ("RUNNING", False),
            ("SUCCEEDED", False),
            ("FAILED", True),
        ):
            with self.subTest(status=status):
                # Act
                self.end_turn(self.turn, status)

                # Assert
                self.assertEqual(refill_state.is_owed(self.list), owed)

    def test_a_retry_starts_a_job_under_the_filters_in_force(self):
        # Arrange
        self.end_turn(self.turn, "FAILED")

        # Act
        refill = self.retry()

        # Assert
        self.assertEqual(refill, "job_started")
        self.job_delay.assert_called_once_with(self.job().id)
        self.assertEqual(self.job().filters["countries"], ["DE"])
        self.assertEqual(self.state(), RUNNING)


class DeadWorkerTests(RefillTestCase):
    def setUp(self):
        super().setUp()
        self.apply(GERMANY)

    def test_a_job_out_of_time_shows_as_failed_when_the_list_is_read(self):
        # Arrange
        self.age(59)
        in_time = self.state()
        version = self.list.version

        # Act
        self.age(1)
        state = self.state()

        # Assert
        self.assertEqual((in_time, state), (RUNNING, FAILED))
        self.assertEqual(self.job().status, "failed")
        self.assertEqual(self.lines(), [FAILED_LINE])
        self.assertGreater(self.list.version, version)

    def test_reading_the_chat_settles_it_too_and_once(self):
        # Arrange
        self.age()

        # Act
        for _ in range(2):
            data = self.service.representation(self.conversation)

        # Assert
        last = data["messages"][-1]
        self.assertEqual(
            (last["role"], last["content"], last["execution_id"]),
            ("assistant", FAILED_LINE, None),
        )
        self.assertEqual(self.lines(), [FAILED_LINE])

    def test_the_line_comes_before_the_message_or_change_that_follows(self):
        # Arrange
        self.age()

        # Act
        self.send("Anyone else?")

        # Assert
        contents = list(
            AgentConversationMessage.objects.order_by("sequence").values_list(
                "content", flat=True
            )
        )
        self.assertEqual(contents[-2:], [FAILED_LINE, "Anyone else?"])

    def test_nobodys_reason_is_waited_for_once_it_is_out_of_time(self):
        # Arrange: the worker died after it had added someone.
        self.lists.record_candidates(self.conversation, [located(5)])
        self.list.entries.create(openalex_id="A5", rank=9, name="Person5 Placeholder")
        while_running = self.pending()

        # Act
        self.age()

        # Assert
        self.assertEqual(while_running, ["A5"])
        self.assertEqual(self.pending(), [])

    def test_a_worker_that_comes_back_too_late_writes_nothing(self):
        # Arrange
        self.age()

        # Act
        status = self.run_job((5, "DE"), model=FakeModel("A5"))

        # Assert
        self.assertEqual(status, "failed")
        self.assertEqual(self.listed(), ["A2", "A4"])
        self.assertFalse(
            self.conversation.recruiting_candidates.filter(openalex_id="A5").exists()
        )
        self.assertEqual(self.lines(), [FAILED_LINE])

    def test_no_turn_ever_starts_by_itself(self):
        # Arrange
        self.age()

        # Act
        with patch(TURN_DELAY) as turn, patch(JOB_DELAY) as job:
            self.state()
            self.service.representation(self.conversation)

        # Assert
        turn.assert_not_called()
        job.assert_not_called()
        self.assertFalse(AgentExecution.objects.exists())

    def test_a_change_after_it_starts_a_new_job(self):
        # Arrange
        self.age()

        # Act
        refill = self.apply(FRANCE)

        # Assert
        self.assertEqual(refill, "job_started")
        self.assertEqual(self.lines(), [FAILED_LINE])
        self.assertEqual(self.state(), RUNNING)


class RetryTests(RefillTestCase):
    def fail(self):
        self.apply(GERMANY)
        self.run_job(oa_client=FakePeople(fail=True))

    def test_a_retry_runs_the_job_again(self):
        # Arrange
        self.fail()
        offered = self.state()

        # Act
        refill = self.retry()
        running = self.state()
        self.run_job((5, "DE"), model=FakeModel("A5"))

        # Assert
        self.assertEqual((offered, refill, running), (FAILED, "job_started", RUNNING))
        self.assertEqual(self.listed(), ["A2", "A4", "A5"])
        self.assertEqual(self.state(), IDLE)
        self.assertEqual(self.lines(), [FAILED_LINE, SHORT_LINE])

    def test_a_retry_while_a_job_is_at_work_starts_no_other(self):
        # Arrange
        self.apply(GERMANY)

        # Act / Assert
        self.assertEqual(self.retry(), "job_started")
        self.assertEqual(self.jobs(), 1)
        self.assertEqual(self.job().status, "running")

    def test_a_retry_of_nothing_does_nothing(self):
        # Act / Assert
        self.assertEqual(self.retry(), "not_needed")
        self.assertEqual(self.jobs(), 0)

    def test_a_retry_while_a_turn_runs_is_refused(self):
        # Arrange
        self.fail()
        self.send()

        # Act / Assert
        with self.assertRaises(AgentConversationBusyError):
            self.retry()

    def test_a_retry_without_budget_is_refused_and_still_offered(self):
        # Arrange
        self.fail()

        # Act / Assert
        with (
            patch(SPEND, side_effect=budget_spent()),
            self.assertRaises(UsageLimitExceededError),
        ):
            self.retry()
        self.assertEqual(self.state(), FAILED)

    def test_nothing_is_offered_once_the_setting_is_off_or_the_pass_ended(self):
        # Arrange
        self.fail()
        cases = (
            override_settings(RESEARCH_AI_RECRUITING_REFILL_JOB="off"),
            patch.object(RecruitingRefillService, "is_enabled", return_value=False),
        )
        for ended in cases:
            with self.subTest(case=ended), ended:
                # Act / Assert: idle, since failed would offer the button.
                self.assertEqual(self.state(), IDLE)
                self.assertEqual(self.retry(), "not_needed")


@override_settings(RESEARCH_AI_RECRUITING_REFILL_JOB="extended")
class AgentAwarenessTests(RefillTestCase):
    def prompt(self, execution):
        """What the model was asked, running the turn."""
        provider = FakeProvider([text_turn("Done.")])
        RecruitingChatService(
            provider=provider,
            oa_client=FakePeople(),
            web_search_client=Mock(configured=False),
            screening_service=Mock(rejects=Mock(return_value=False)),
        ).run_turn(execution.id)
        return provider.calls[0]

    def test_the_agent_hears_that_a_refill_was_cut_short(self):
        # Arrange
        self.apply(GERMANY)

        # Act
        prompt = self.prompt(self.send("Anyone else?"))[-1].content[0].text

        # Assert
        self.assertTrue(prompt.startswith(NOTE))
        self.assertIn("Filters now in force: Germany.", prompt)
        self.assertIn(REFILL_CUT_SHORT, prompt)
        self.assertTrue(prompt.endswith("\n\nAnyone else?"))

    def test_it_hears_so_even_when_nothing_on_the_list_changed(self):
        # Arrange
        self.apply(GERMANY)
        RecruitingList.objects.update(unread_change_version=None)

        # Act
        prompt = self.prompt(self.send("Anyone else?"))[-1].content[0].text

        # Assert
        self.assertTrue(prompt.startswith(NOTE))
        self.assertIn(REFILL_CUT_SHORT, prompt)

    def test_it_hears_so_of_a_job_that_failed(self):
        # Arrange
        self.apply(GERMANY)
        self.run_job(oa_client=FakePeople(fail=True))

        # Act
        prompt = self.prompt(self.send("Anyone else?"))[-1].content[0].text

        # Assert
        self.assertIn(REFILL_CUT_SHORT, prompt)

    def test_a_refill_that_was_done_was_not_cut_short(self):
        # Arrange
        self.apply(GERMANY)
        self.run_job((5, "DE"), model=FakeModel("A5"))

        # Act
        prompt = self.prompt(self.send("Anyone else?"))[-1].content[0].text

        # Assert
        self.assertIn("Filters now in force: Germany.", prompt)
        self.assertNotIn(REFILL_CUT_SHORT, prompt)

    def test_set_list_is_refused_until_the_agent_reads_what_the_job_added(self):
        # Arrange: the agent's older picture of the list would drop A5.
        self.apply(GERMANY)
        RecruitingList.objects.update(unread_change_version=None)
        stale = RecruitingListToolset(conversation=self.conversation)
        tools = {tool.name: tool.handler for tool in stale.build_tools()}
        tools["read_list"]({})
        self.run_job((5, "DE"), model=FakeModel("A5"))

        # Act
        result = tools[SET_LIST]({"people": [{"openalex_id": "A2"}], "brief": BRIEF})

        # Assert
        self.assertEqual(result, {"error": UNREAD_CHANGE_ERROR})
        self.assertEqual(self.listed(), ["A2", "A4", "A5"])

    def test_the_closing_line_is_in_the_chat_but_not_in_the_models_context(self):
        # Arrange
        first = self.send("A first message")
        self.prompt(first)
        self.apply(GERMANY)
        self.run_job((5, "DE"), (6, "DE"), model=FakeModel("A5", "A6"))

        # Act
        second = self.send("Anyone else?")
        messages = self.prompt(second)

        # Assert
        second.refresh_from_db()
        self.assertEqual(second.status, "SUCCEEDED")
        self.assertEqual(second.context_parent_id, first.id)
        text = " ".join(b.text for m in messages for b in m.content)
        self.assertNotIn(UPDATED_LINE, text)
        chat = self.service.representation(self.conversation)
        self.assertEqual(
            [(m["role"], m["content"]) for m in chat["messages"][1:]],
            [
                ("user", "A first message"),
                ("assistant", "Done."),
                ("user", "Filters changed: Germany"),
                ("assistant", UPDATED_LINE),
                ("user", "Anyone else?"),
                ("assistant", "Done."),
            ],
        )
        self.assertFalse(
            any(e["assistant_message_pending"] for e in chat["executions"])
        )

    def test_the_closing_line_is_no_message_since(self):
        # Arrange
        self.apply(GERMANY)
        self.run_job()

        # Act
        refill = self.apply(NO_FILTERS)

        # Assert
        self.assertEqual(self.lines(), [SHORT_LINE])
        self.assertEqual(refill, "not_needed")
        self.assertEqual(self.listed(), ["A1", "A2", "A3", "A4"])


class FreeAccountTests(RefillTestCase):
    @override_settings(RESEARCH_AI_RECRUITING_OPEN=True)
    def test_a_free_account_gets_nothing_new(self):
        # Arrange: a free account's own search, brief, searches and all.
        self.user = make_user("free")
        self.conversation = self.service.create_conversation(self.user, title="Chem")
        self.put(located(1), located(2))
        self.lists.save_searches(self.conversation, [{"description": "x"}])
        RecruitingList.objects.filter(conversation=self.conversation).update(
            refill_owed_attempt=0
        )

        # Act
        data = self.service.get_list(self.conversation)
        retried = self.retry()

        # Assert
        self.assertEqual(data["refill"], IDLE)
        self.assertEqual([p["reason_pending"] for p in data["people"]], [False, False])
        self.assertFalse(data["filters_editable"])
        self.assertEqual(retried, "not_needed")
        self.assertEqual(self.jobs(), 0)

    def test_a_chat_without_a_list_has_an_idle_refill(self):
        # Arrange
        conversation = self.service.create_conversation(self.user)

        # Act / Assert
        data = self.service.get_list(conversation)
        self.assertEqual(data["refill"], IDLE)
        self.assertFalse(RecruitingList.objects.filter(conversation=conversation))
