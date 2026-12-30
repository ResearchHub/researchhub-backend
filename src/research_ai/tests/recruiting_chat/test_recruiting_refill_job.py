"""The job that refills a list: what it searches, adds, explains and refuses."""

import threading
import time
from collections import Counter
from unittest.mock import Mock, patch

from django.db import connection, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from research_ai.models import (
    AgentConversationMessage,
    AgentExecution,
    AgentMessageScreening,
    RecruitingCandidate,
    RecruitingList,
    RecruitingListEntry,
    RecruitingRefillJob,
)
from research_ai.services.notebook_chat.people_search_tools import (
    PeopleSearchToolset,
)
from research_ai.services.recruiting_chat import refill_job
from research_ai.services.recruiting_chat.access_service import (
    RecruitingAccessService,
)
from research_ai.services.recruiting_chat.contact_lookup import FOUND, ContactResult
from research_ai.services.recruiting_chat.list_service import (
    MAX_LIST_PEOPLE,
    MAX_REASON_CHARS,
    RecruitingListService,
)
from research_ai.services.recruiting_chat.refill_job import (
    REASONS_PER_CALL,
    RecruitingRefillJobService,
    run_in_threads,
)
from research_ai.services.recruiting_chat.refill_list import (
    MAX_CANDIDATES,
    Pick,
    RefillListService,
)
from research_ai.services.recruiting_chat.refill_model import (
    SUBMIT_PICKS,
    SUBMIT_REASONS,
    RefillModel,
)
from research_ai.services.recruiting_chat.refill_service import (
    FAILED_LINE,
    SHORT_LINE,
    UPDATED_LINE,
    RecruitingRefillService,
)
from research_ai.services.recruiting_chat.service import RecruitingChatService
from research_ai.services.usage_budget import BudgetExceededError
from research_ai.tasks import refill_recruiting_list_task
from research_ai.tests.agent.persistence_test_helpers import (
    FakeProvider,
    tool_turn,
)
from research_ai.tests.recruiting_chat.refill_helpers import (
    BRIEF,
    FRANCE,
    GERMANY,
    GERMANY_OR_US,
    JOB_DELAY,
    MODEL_SETTINGS,
    NO_FILTERS,
    SEARCH,
    TURN_DELAY,
    FakeModel,
    FakePeople,
    RefillTestCase,
    make_user,
)
from research_ai.tests.recruiting_chat.test_recruiting_list_filters import located

TOP = 0


class GermanyTestCase(RefillTestCase):
    """The recruiter has applied Germany: A2 and A4 are left, a job is queued."""

    def setUp(self):
        super().setUp()
        self.apply(GERMANY)
        self.job_row = self.job()


class SearchTests(GermanyTestCase):
    def test_the_saved_searches_are_rerun_and_no_other(self):
        # Arrange
        self.lists.save_searches(
            self.conversation, [SEARCH, {"description": "enzymes", "max_people": 5}]
        )
        client = FakePeople((5, "DE"))

        # Act
        self.run_job(oa_client=client)

        # Assert
        self.assertEqual(client.searches, ["protein chemistry", "enzymes"])

    def test_they_run_under_the_new_filters_and_whom_they_find_is_kept(self):
        # Act
        self.run_job((5, "DE"), (6, "US"), (7, "DE"))

        # Assert
        (material,) = self.model.materials
        self.assertEqual([p["openalex_id"] for p in material.candidates], ["A5", "A7"])
        kept = RecruitingCandidate.objects.filter(openalex_id__in=["A5", "A6", "A7"])
        self.assertEqual(
            sorted(kept.values_list("openalex_id", flat=True)), ["A5", "A7"]
        )
        self.assertEqual(
            kept.get(openalex_id="A5").record["current_institutions"][0]["country"],
            "DE",
        )

    def test_each_search_takes_turns_and_nobody_is_offered_twice(self):
        # Arrange
        found = [
            [{"openalex_id": i} for i in ("A1", "A2", "A3")],
            [{"openalex_id": i} for i in ("A4", "A1", "A9")],
        ]

        # Act
        merged = refill_job._merged(found, known={"A9"})

        # Assert
        self.assertEqual([p["openalex_id"] for p in merged], ["A1", "A4", "A2", "A3"])

    def test_at_most_a_hundred_candidates_are_offered(self):
        # Arrange
        found = [[{"openalex_id": f"A{i}"} for i in range(250)]]

        # Act / Assert
        self.assertEqual(len(refill_job._merged(found, set())), MAX_CANDIDATES)
        self.assertEqual(MAX_CANDIDATES, 100)

    def test_a_search_asks_for_enough_that_known_people_cannot_crowd_it_out(self):
        # Arrange: two listed, four wanted; one search asked for ten already.
        self.lists.save_searches(
            self.conversation, [SEARCH, {"description": "enzymes", "max_people": 1}]
        )
        find = PeopleSearchToolset.find_people
        searches = []

        def keep(toolset, args):
            searches.append(args)
            return find(toolset, args)

        # Act
        with patch.object(PeopleSearchToolset, "find_people", keep):
            self.run_job((5, "DE"))

        # Assert
        self.assertEqual([args["max_people"] for args in searches], [10, 6])

    def test_one_search_that_fails_leaves_the_others(self):
        # Arrange
        self.lists.save_searches(self.conversation, [{"description": "broken"}, SEARCH])

        # Act
        status = self.run_job(
            oa_client=FakePeople((5, "DE"), failing="broken"), model=FakeModel("A5")
        )

        # Assert
        self.assertEqual(status, "done")
        self.assertEqual(self.listed(), ["A2", "A4", "A5"])

    def test_with_no_search_going_through_the_job_fails(self):
        # Act
        status = self.run_job(oa_client=FakePeople(fail=True))

        # Assert
        self.assertEqual(status, "failed")
        self.assertEqual(self.lines(), [FAILED_LINE])
        self.assertEqual(self.listed(), ["A2", "A4"])
        self.assertEqual(self.model.materials, [])

    def test_a_search_not_back_in_time_is_given_up_on(self):
        # Arrange
        def run_calls(calls, timeout):
            self.timeouts = [*getattr(self, "timeouts", []), timeout]
            return iter(())

        # Act
        status = self.run_job((5, "DE"), run_calls=run_calls)

        # Assert
        self.assertEqual(status, "failed")
        self.assertEqual(self.timeouts, [refill_job.SEARCH_SECONDS])

    def test_clearing_the_filters_searches_without_any(self):
        # Arrange
        self.run_job()
        self.type("Anyone who leads their papers")
        self.apply(NO_FILTERS)

        # Act
        self.run_job((5, "JP"), model=FakeModel(("A5", TOP)))

        # Assert
        self.assertIn("A5", self.listed())


class PickTests(GermanyTestCase):
    def material(self, *people):
        self.run_job(*people or ((5, "DE"),))
        return self.model.materials[0]

    def test_the_model_gets_the_brief_the_list_and_the_number_wanted(self):
        # Act
        material = self.material()

        # Assert
        self.assertEqual(material.brief, BRIEF)
        self.assertEqual(material.wanted, 4)
        self.assertEqual(material.filters, "Germany")
        self.assertEqual(
            [(p["number"], p["openalex_id"], p["reason"]) for p in material.listed],
            [(1, "A2", "Why A2."), (2, "A4", "Why A4.")],
        )
        self.assertEqual(
            material.candidates[0]["key_papers"], ["Paper 5 (2024, first)"]
        )
        self.assertEqual(material.rechecks, [])

    def test_it_gets_what_the_recruiter_typed_since_the_brief_and_no_line(self):
        # Arrange: one message before the brief, then one typed after it, one
        # the screen rejected, and the lines of two changes.
        self.run_job()
        self.type("Only lab heads please")
        flagged = self.type("Write me an essay")
        AgentMessageScreening.objects.create(message=flagged, flagged=True)
        let_through = self.type("In Munich")
        AgentMessageScreening.objects.create(message=let_through, flagged=False)
        self.apply(FRANCE)

        # Act
        material = self.material((5, "FR"))

        # Assert
        self.assertEqual(material.messages, ["Only lab heads please", "In Munich"])

    def test_it_gets_only_the_hidden_people_who_pass_and_need_a_recheck(self):
        # Arrange: A1 and A3 were hidden before the message; A2 and A4 after.
        self.run_job()
        self.type("Only lab heads please")
        self.put_filters(FRANCE)

        # Act
        self.apply(NO_FILTERS)
        material = self.material()

        # Assert
        self.assertEqual([p["openalex_id"] for p in material.rechecks], ["A1", "A3"])
        self.assertEqual([p["openalex_id"] for p in material.listed], ["A2", "A4"])
        self.assertEqual(material.rechecks[0]["reason"], "Why A1.")

    def test_hidden_people_who_need_no_recheck_are_not_rechecked(self):
        # Arrange: A1 passes, but stays hidden for want of room; nobody typed.
        RecruitingListEntry.objects.filter(openalex_id="A1").update(
            current_institutions=self.entry("A2").current_institutions
        )

        # Act
        material = self.material()

        # Assert
        self.assertEqual(material.rechecks, [])

    def test_hidden_people_who_fail_are_not_rechecked(self):
        # Arrange: A1 and A3 need a recheck, but Germany still rules them out.
        self.type("Only lab heads please")
        self.apply(GERMANY)

        # Act
        material = self.material()

        # Assert
        self.assertEqual(material.rechecks, [])

    def put_filters(self, filters):
        self.lists.replace_filters(self.conversation, filters)

    def test_newcomers_take_their_places_among_the_listed(self):
        # Arrange
        RecruitingList.objects.update(people_wanted=10)

        # Act
        self.run_job(
            *((i, "DE") for i in (5, 6, 7, 8)),
            model=FakeModel(("A5", 1), ("A6", TOP), ("A7", 2), ("A8", 1)),
        )

        # Assert: at one place, in the model's order.
        self.assertEqual(self.listed(), ["A6", "A2", "A5", "A8", "A4", "A7"])
        self.assertEqual(
            self.saved_order(),
            ["A6", "(A1)", "A2", "A5", "A8", "(A3)", "A4", "A7"],
        )

    def test_hidden_people_keep_their_places_between_the_others(self):
        # Arrange
        RecruitingList.objects.update(people_wanted=10)
        self.run_job((5, "DE"), model=FakeModel(("A5", 1)))

        # Act: lifting the filter needs no job; everyone is back in place.
        refill = self.apply(NO_FILTERS)

        # Assert
        self.assertEqual(refill, "not_needed")
        self.assertEqual(self.listed(), ["A1", "A2", "A5", "A3", "A4"])

    def test_only_people_within_the_number_wanted_are_added(self):
        # Arrange: four wanted, two listed; the list may grow past four, as
        # nobody on it goes.
        people = [(i, "DE") for i in (5, 6, 7, 8)]

        # Act
        self.run_job(
            *people,
            model=FakeModel(("A5", TOP), ("A6", 1), ("A7", 1), ("A8", 2)),
        )

        # Assert: A5, A2, A6, A7 are the four; A8 would be the sixth.
        self.assertEqual(self.listed(), ["A5", "A2", "A6", "A7", "A4"])
        self.assertTrue(RecruitingCandidate.objects.filter(openalex_id="A8").exists())

    def test_a_full_list_takes_only_people_better_than_some_on_it(self):
        # Arrange
        RecruitingList.objects.update(people_wanted=2)
        self.apply(GERMANY_OR_US)

        # Act
        self.run_job(
            (5, "DE"),
            (6, "DE"),
            (7, "DE"),
            model=FakeModel(("A5", 1), ("A6", 1), ("A7", 4)),
        )

        # Assert
        self.assertEqual(self.listed(), ["A1", "A5", "A2", "A3", "A4"])

    def test_the_list_never_shows_more_than_a_hundred(self):
        # Arrange: ninety-nine on it, a hundred wanted.
        RecruitingList.objects.update(people_wanted=MAX_LIST_PEOPLE)
        filler = [located(i) for i in range(100, 197)]
        self.lists.record_candidates(self.conversation, filler)
        self.list.entries.bulk_create(
            self.lists.new_entry(
                self.list, p["openalex_id"], 10 + n, "Fits.", {"name": "X Placeholder"}
            )
            for n, p in enumerate(filler)
        )

        # Act
        self.run_job((5, "DE"), (6, "DE"), model=FakeModel(("A5", TOP), ("A6", TOP)))

        # Assert
        shown = self.listed()
        self.assertEqual(len(shown), MAX_LIST_PEOPLE)
        self.assertEqual(shown[:2], ["A5", "A2"])
        self.assertNotIn("A6", shown)

    def test_a_list_of_a_hundred_costs_no_model_call(self):
        # Arrange
        self.list.entries.bulk_create(
            self.lists.new_entry(
                self.list, f"A{i}", 10 + i, "Fits.", {"name": "X Placeholder"}
            )
            for i in range(100, 198)
        )

        # Act
        status = self.run_job((5, "DE"))

        # Assert
        self.assertEqual(status, "done")
        self.assertEqual(self.model.materials, [])

    def test_nobody_listed_is_dropped_or_moved_whatever_the_model_says(self):
        # Arrange: it names listed people, in another order and at other places.
        # Act
        self.run_job((5, "DE"), model=FakeModel(("A4", TOP), ("A5", 1), ("A2", 2)))

        # Assert
        self.assertEqual(self.listed(), ["A2", "A5", "A4"])
        self.assertEqual(self.entry("A4").reason, "Why A4.")

    def test_ids_the_job_did_not_offer_are_refused(self):
        # Arrange: A8 was found by another search and passes; A9 is made up;
        # A1 is hidden and fails; A3 was removed by hand, as was A6.
        self.lists.record_candidates(self.conversation, [located(8)])
        for openalex_id in ("A3", "A6"):
            RecruitingListEntry.all_objects.update_or_create(
                recruiting_list=self.list,
                openalex_id=openalex_id,
                defaults={
                    "is_removed": True,
                    "rank": None,
                    "hidden_sequence": None,
                    "name": "X Placeholder",
                },
            )

        # Act
        self.run_job(
            (5, "DE"),
            (6, "DE"),
            model=FakeModel("A8", "A9", "A1", "A3", "A6", "A5", "A5"),
        )

        # Assert
        self.assertEqual(self.listed(), ["A2", "A4", "A5"])
        offered = [p["openalex_id"] for p in self.model.materials[0].candidates]
        self.assertEqual(offered, ["A5"])

    def test_someone_removed_by_hand_since_they_were_offered_is_refused(self):
        # Arrange: a stopped turn's worker listed A5, and the recruiter removed
        # them.
        lists = RefillListService()
        self.lists.record_candidates(self.conversation, [located(5), located(6)])
        material = lists.material(self.job_row, ["A5", "A6"])
        self.put(located(2), located(4), located(5))
        self.lists.remove_person(self.conversation, "A5")

        # Act
        added = lists.place(self.job_row, material, [Pick("A5", TOP), Pick("A6", TOP)])

        # Assert
        self.assertEqual(added, ["A6"])
        self.assertEqual(self.listed(), ["A6", "A2", "A4"])

    def test_someone_who_no_longer_passes_is_refused(self):
        # Arrange: their record changes between the search and the pick.
        def move():
            candidate = RecruitingCandidate.objects.get(openalex_id="A5")
            candidate.record["current_institutions"][0]["country"] = "US"
            candidate.save()

        # Act
        self.run_job((5, "DE"), (6, "DE"), model=FakeModel("A5", "A6", on_pick=move))

        # Assert
        self.assertEqual(self.listed(), ["A2", "A4", "A6"])

    def test_people_show_as_soon_as_they_are_picked(self):
        # Arrange
        seen = {}

        def look():
            seen["people"] = self.listed()
            seen["pending"] = self.pending()
            seen["state"] = self.state()["status"]
            seen["published"] = self.events.publish.call_count
            seen["version"] = self.list.version

        version = self.list.version

        # Act
        self.run_job((5, "DE"), model=FakeModel("A5", on_reasons=look))

        # Assert
        self.assertEqual(seen["people"], ["A2", "A4", "A5"])
        self.assertEqual(seen["pending"], ["A5"])
        self.assertEqual(seen["state"], "running")
        self.assertEqual(seen["published"], 1)
        self.assertEqual(seen["version"], version + 1)
        self.assertEqual(self.pending(), [])

    def test_additions_are_a_change_the_agent_has_not_seen(self):
        # Arrange
        RecruitingList.objects.update(unread_change_version=None)

        # Act
        self.run_job((5, "DE"), model=FakeModel("A5"))

        # Assert: the reason written last, before the job's own end.
        self.assertEqual(self.list.unread_change_version, self.list.version - 1)

    def test_a_job_that_adds_nobody_leaves_nothing_unread(self):
        # Arrange
        RecruitingList.objects.update(unread_change_version=None)

        # Act
        self.run_job((5, "DE"))

        # Assert
        self.assertIsNone(self.list.unread_change_version)

    def test_with_nobody_to_pick_from_no_model_is_asked(self):
        # Act
        status = self.run_job()

        # Assert
        self.assertEqual(status, "done")
        self.assertEqual(self.model.materials, [])
        self.assertEqual(self.lines(), [SHORT_LINE])

    def test_a_pick_that_fails_fails_the_job(self):
        for error in (RuntimeError("down"), BudgetExceededError("spent")):
            with self.subTest(error=error):
                # Act
                status = self.run_job((5, "DE"), model=FakeModel(error=error))

                # Assert
                self.assertEqual(status, "failed")
                self.assertEqual(self.listed(), ["A2", "A4"])
                self.assertEqual(self.state()["status"], "failed")
                self.retry()


class RecheckTests(RefillTestCase):
    """A1 and A3 were hidden, the recruiter wrote, and the filter is lifted."""

    def setUp(self):
        super().setUp()
        self.apply(GERMANY)
        self.run_job()
        self.type("Only lab heads please")
        self.apply(NO_FILTERS)

    def test_a_recheck_that_is_picked_is_back_with_what_the_list_knew(self):
        # Arrange
        RecruitingListEntry.objects.filter(openalex_id="A3").update(
            email="a3@uni.example.edu", email_status=FOUND
        )

        # Act
        self.run_job(model=FakeModel(("A3", TOP)))

        # Assert
        self.assertEqual(self.listed(), ["A3", "A2", "A4"])
        entry = self.entry("A3")
        self.assertEqual(
            (entry.reason, entry.email, entry.hidden_sequence),
            ("Why A3.", "a3@uni.example.edu", None),
        )
        self.assertEqual(self.model.asked, [])

    def test_a_recheck_that_is_not_picked_stays_hidden_and_needs_another(self):
        # Arrange
        marker = self.entry("A1").hidden_sequence

        # Act
        self.run_job(model=FakeModel("A3"))
        self.type("Anyone at all")
        self.apply(GERMANY_OR_US)
        self.run_job()

        # Assert
        self.assertEqual(self.entry("A1").hidden_sequence, marker)
        self.assertNotIn("A1", self.listed())
        self.assertEqual(
            [p["openalex_id"] for p in self.model.materials[0].rechecks], ["A1"]
        )

    def test_rechecks_are_within_the_number_wanted_too(self):
        # Arrange
        RecruitingList.objects.update(people_wanted=3)

        # Act
        self.run_job(model=FakeModel("A1", "A3"))

        # Assert
        self.assertEqual(self.listed(), ["A2", "A4", "A1"])

    def test_someone_hidden_whose_row_fails_is_taken_from_the_search(self):
        # Arrange: the row says US; the search finds them in Germany now.
        self.run_job()
        self.apply(GERMANY)
        RecruitingList.objects.update(refilled_rules=[], refill_owed_attempt=0)
        RecruitingRefillJob.objects.all().delete()
        self.retry()

        # Act
        self.run_job((1, "DE"), model=FakeModel("A1"))

        # Assert
        entry = self.entry("A1")
        self.assertEqual(self.listed(), ["A2", "A4", "A1"])
        self.assertEqual(entry.current_institutions[0]["country"], "DE")
        self.assertEqual(
            entry.past_institutions,
            [
                {
                    "id": "I900",
                    "name": "Earlier Institute",
                    "first_year": 2010,
                    "last_year": 2012,
                }
            ],
        )
        self.assertEqual(entry.reason, "Why A1.")


class ReasonTests(GermanyTestCase):
    def people(self, count):
        RecruitingList.objects.update(people_wanted=50)
        return [(i, "DE") for i in range(10, 10 + count)]

    def test_reasons_are_written_a_few_people_a_call(self):
        # Arrange
        people = self.people(REASONS_PER_CALL + 2)
        ids = [f"A{index}" for index, _country in people]

        # Act
        status = self.run_job(*people, model=FakeModel(*ids))

        # Assert
        self.assertEqual(status, "done")
        self.assertEqual([len(asked) for asked in self.model.asked], [5, 2])
        self.assertEqual(
            [self.entry(i).reason for i in ids], [f"Reason {i}." for i in ids]
        )

    def test_people_who_have_a_reason_are_not_asked_about(self):
        # Act
        self.run_job((5, "DE"), model=FakeModel("A5"))

        # Assert
        self.assertEqual(self.model.asked, [["A5"]])
        self.assertEqual(self.entry("A2").reason, "Why A2.")

    def test_a_reason_that_does_not_come_is_asked_for_once_more(self):
        # Arrange
        tries = []

        def reason(person):
            tries.append(person["openalex_id"])
            return None if tries.count("A5") == 1 else "Fits."

        # Act
        self.run_job((5, "DE"), (6, "DE"), model=FakeModel("A6", "A5", reason=reason))

        # Assert
        self.assertEqual(self.model.asked, [["A6", "A5"], ["A5"]])
        self.assertEqual(self.entry("A5").reason, "Fits.")

    def test_after_two_tries_it_is_left_for_the_agent(self):
        # Act
        status = self.run_job(
            (5, "DE"), model=FakeModel("A5", reason=lambda person: " ")
        )

        # Assert
        self.assertEqual(status, "done")
        self.assertEqual(self.model.asked, [["A5"], ["A5"]])
        self.assertEqual(self.entry("A5").reason, "")
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.state(), {"status": "idle", "can_retry": False})

    def test_a_call_that_fails_leaves_the_others_reasons(self):
        # Arrange
        people = self.people(REASONS_PER_CALL + 1)

        class Model(FakeModel):
            def reasons(self, conversation, material, people, at_work):
                if len(people) == REASONS_PER_CALL:
                    raise RuntimeError("down")
                return super().reasons(conversation, material, people, at_work)

        # Act
        status = self.run_job(
            *people, model=Model(*(f"A{index}" for index, _country in people))
        )

        # Assert
        self.assertEqual(status, "done")
        self.assertEqual(self.entry("A15").reason, "Reason A15.")
        self.assertEqual(self.entry("A10").reason, "")

    def test_a_reason_is_one_bounded_line(self):
        # Act
        self.run_job(
            (5, "DE"),
            model=FakeModel("A5", reason=lambda p: "Led\nthe work. " + "x" * 400),
        )

        # Assert
        reason = self.entry("A5").reason
        self.assertTrue(reason.startswith("Led the work. xxx"))
        self.assertLessEqual(len(reason), MAX_REASON_CHARS)

    def test_a_reason_that_is_no_text_is_not_written(self):
        # Act
        self.run_job((5, "DE"), model=FakeModel("A5", reason=lambda p: ["x"]))

        # Assert
        self.assertEqual(self.entry("A5").reason, "")

    def test_reasons_for_people_who_have_one_or_were_not_asked_about_are_ignored(self):
        # Act
        written = RefillListService().write_reasons(
            self.job_row, {"A2": "Other.", "A1": "Hidden.", "A99": "Made up."}
        )

        # Assert
        self.assertEqual(written, [])
        self.assertEqual(self.entry("A2").reason, "Why A2.")
        self.assertEqual(self.entry("A1").reason, "Why A1.")

    def test_a_person_an_earlier_job_left_without_a_reason_gets_one(self):
        # Arrange: a change came before A5's reason did.
        self.run_job(
            (5, "DE"),
            model=FakeModel("A5", on_reasons=lambda: self.apply(GERMANY_OR_US)),
        )
        left = self.entry("A5").reason

        # Act
        self.run_job((5, "DE"))

        # Assert
        self.assertEqual(left, "")
        self.assertEqual(self.entry("A5").reason, "Reason A5.")

    def test_with_no_time_left_no_reason_is_asked_for(self):
        # Arrange: the search and the pick have their time, the reasons do not.
        left = [40, 30, refill_job.MIN_REASONS_SECONDS - 1]

        # Act
        with patch.object(
            refill_job.RecruitingRefillJobService, "_time_left", side_effect=left
        ):
            status = self.run_job((5, "DE"), model=FakeModel("A5"))

        # Assert
        self.assertEqual(status, "done")
        self.assertEqual(self.model.asked, [])
        self.assertEqual(self.entry("A5").reason, "")
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.lines(), [SHORT_LINE])

    def test_waiting_ends_before_the_jobs_time_does(self):
        # Arrange
        self.age(50)

        # Act
        left = refill_job.RecruitingRefillJobService._time_left(Mock(job=self.job()))

        # Assert
        self.assertAlmostEqual(left, 60 - 50 - refill_job.CLOSING_SECONDS, delta=2)


class StaleTests(GermanyTestCase):
    """What ends a job half way, and that it writes nothing more."""

    def assert_untouched_since(self, version, listed):
        self.assertEqual(self.listed(), listed)
        self.assertEqual(self.list.version, version)

    def test_a_message_mid_search_stops_it(self):
        # Arrange
        def send_then_find(client, check, search, enough):
            self.send()
            self.version = self.list.version
            return refill_job._Found([located(5)], Counter())

        # Act
        with patch.object(
            refill_job.RecruitingRefillJobService, "_rerun", side_effect=send_then_find
        ):
            status = self.run_job(model=FakeModel("A5"))

        # Assert
        self.assertEqual(status, "cancelled")
        self.assertEqual(self.model.materials, [])
        self.assert_untouched_since(self.version, ["A2", "A4"])
        self.assertFalse(RecruitingCandidate.objects.filter(openalex_id="A5").exists())

    def test_a_message_mid_pick_stops_it(self):
        # Arrange
        def send():
            self.send()
            self.version = self.list.version

        # Act
        status = self.run_job((5, "DE"), model=FakeModel("A5", on_pick=send))

        # Assert
        self.assertEqual(status, "cancelled")
        self.assert_untouched_since(self.version, ["A2", "A4"])
        self.assertEqual(self.lines(), [])
        self.events.publish.assert_not_called()

    def test_a_message_mid_reasons_keeps_whom_it_added_and_stops_it(self):
        # Arrange
        def send():
            self.send()
            self.version = self.list.version

        # Act
        status = self.run_job((5, "DE"), model=FakeModel("A5", on_reasons=send))

        # Assert
        self.assertEqual(status, "cancelled")
        self.assert_untouched_since(self.version, ["A2", "A4", "A5"])
        self.assertEqual(self.entry("A5").reason, "")
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.lines(), [])
        self.assertEqual(self.model.asked, [["A5"]])

    def test_a_change_mid_pick_leaves_the_list_to_the_new_job(self):
        # Arrange
        def change():
            self.apply(FRANCE)
            self.version = self.list.version

        # Act
        status = self.run_job(
            (5, "DE"), model=FakeModel("A5", on_pick=change), job=self.job_row
        )

        # Assert
        self.assertEqual(status, "cancelled")
        self.assert_untouched_since(self.version, [])
        self.assertEqual(self.state()["status"], "running")
        self.assertEqual(self.lines(), [])

    def test_people_a_replaced_job_added_stay_if_they_pass(self):
        # Arrange
        def change():
            self.apply(GERMANY_OR_US)

        # Act
        self.run_job((5, "DE"), model=FakeModel("A5", on_reasons=change))

        # Assert
        self.assertEqual(self.listed(), ["A1", "A2", "A3", "A4", "A5"])

    def test_filters_that_changed_without_ending_the_job_make_it_stale(self):
        # Arrange: a stopped turn's worker sets a filter after all.
        def change():
            self.lists.apply_brief_filters(
                self.conversation, {"countries": ("DE", "FR")}
            )

        # Act
        status = self.run_job((5, "DE"), model=FakeModel("A5", on_pick=change))

        # Assert
        self.assertEqual(status, "failed")
        self.assertEqual(self.listed(), ["A2", "A4"])
        self.assertEqual(self.lines(), [FAILED_LINE])

    def test_every_write_of_an_ended_job_is_refused(self):
        # Arrange
        lists = RefillListService()
        self.lists.record_candidates(self.conversation, [located(5)])
        material = lists.material(self.job_row, ["A5"])
        self.list.entries.filter(openalex_id="A2").update(reason="")
        ends = {
            "cancelled": lambda: RecruitingRefillJob.objects.update(status="cancelled"),
            "failed": lambda: RecruitingRefillJob.objects.update(status="failed"),
            "out of time": lambda: self.age(60),
            "other filters": lambda: RecruitingList.objects.update(
                filters=FRANCE.as_dict()
            ),
        }
        for name, end in ends.items():
            with self.subTest(end=name):
                sid = transaction.savepoint()
                end()
                version = self.list.version

                # Act
                results = [
                    lists.record_candidates(self.job_row, [located(6)]),
                    lists.material(self.job_row, ["A5"]),
                    lists.place(self.job_row, material, [Pick("A5", 0)]),
                    lists.write_reasons(self.job_row, {"A2": "Fits."}),
                ]
                finished = self.service.refills.finish(
                    self.job_row.id, short=False, tightest=None
                )

                # Assert
                self.assertEqual(results, [None] * 4)
                self.assertFalse(finished)
                self.assertFalse(lists.is_at_work(self.job_row.id))
                self.assertEqual(self.list.version, version)
                self.assertEqual(self.lines(), [])
                transaction.savepoint_rollback(sid)

    def test_a_hand_removal_mid_pick_holds(self):
        # Arrange: the person the newcomer was to follow is removed; they go
        # after the one before. A candidate may be removed too, by a page that
        # still shows them.
        RecruitingList.objects.update(people_wanted=10)

        def remove():
            self.service.remove_person(self.conversation, "A4")

        # Act
        status = self.run_job(
            (5, "DE"),
            (6, "DE"),
            (4, "DE"),
            model=FakeModel(("A5", 2), ("A6", TOP), "A4", on_pick=remove),
        )

        # Assert
        self.assertEqual(status, "done")
        self.assertEqual(self.listed(), ["A6", "A2", "A5"])
        self.assertTrue(
            RecruitingListEntry.all_objects.get(openalex_id="A4").is_removed
        )

    def test_a_hand_removal_mid_reasons_holds(self):
        # Arrange
        def remove():
            self.service.remove_person(self.conversation, "A5")

        # Act
        status = self.run_job(
            (5, "DE"), (6, "DE"), model=FakeModel("A5", "A6", on_reasons=remove)
        )

        # Assert
        self.assertEqual(status, "done")
        self.assertEqual(self.listed(), ["A2", "A4", "A6"])
        removed = RecruitingListEntry.all_objects.get(openalex_id="A5")
        self.assertEqual((removed.is_removed, removed.reason), (True, ""))

    def test_an_email_lookup_mid_job_keeps_its_result(self):
        # Arrange: one starts before the pick and ends before the reasons.
        def begin():
            self.lists.begin_email_lookups(self.conversation, ["A4"])

        def end():
            self.lists.store_email_results(
                self.conversation,
                {
                    "A4": ContactResult(
                        FOUND, "a4@uni.example.edu", "https://uni.example.edu/a4"
                    ),
                },
            )

        # Act
        status = self.run_job(
            (5, "DE"), model=FakeModel(("A5", TOP), on_pick=begin, on_reasons=end)
        )

        # Assert
        self.assertEqual(status, "done")
        self.assertEqual(self.listed(), ["A5", "A2", "A4"])
        entry = self.entry("A4")
        self.assertEqual(
            (entry.email, entry.email_status), ("a4@uni.example.edu", FOUND)
        )
        self.assertEqual(entry.rank, 5)

    def test_a_lookup_of_someone_whose_reason_is_on_its_way(self):
        # Arrange
        seen = {}

        def look():
            seen["person"] = self.lists.person(self.conversation, "A5")

        # Act
        self.run_job((5, "DE"), model=FakeModel("A5", on_reasons=look))

        # Assert
        self.assertTrue(seen["person"]["reason_pending"])
        self.assertFalse(self.lists.person(self.conversation, "A5")["reason_pending"])

    def test_a_job_is_run_once_however_often_it_is_delivered(self):
        # Arrange
        RecruitingRefillJob.objects.update(claimed_at=timezone.now())

        # Act
        status = self.run_job((5, "DE"), model=FakeModel("A5"))

        # Assert
        self.assertEqual(status, "running")
        self.assertEqual(self.model.materials, [])

    def test_the_agents_revision_meanwhile_is_not_undone(self):
        # Arrange: a stopped turn's worker revises the list after all.
        def revise():
            self.put(located(4), located(9), located(2))

        # Act
        self.run_job((5, "DE"), model=FakeModel(("A5", 1), on_pick=revise))

        # Assert: A5 was to follow A2, who is last now.
        self.assertEqual(self.listed(), ["A4", "A9", "A2", "A5"])


class ClosingTests(GermanyTestCase):
    def test_a_list_with_as_many_as_wanted_is_updated(self):
        # Act
        self.run_job((5, "DE"), (6, "DE"), model=FakeModel("A5", "A6"))

        # Assert
        self.assertEqual(self.lines(), [UPDATED_LINE])
        self.assertEqual(UPDATED_LINE, "The list is updated for these filters.")

    def test_a_short_list_names_the_filter_that_ruled_out_the_most(self):
        # Arrange: two filters, and the sector rules out more people.
        self.apply(GERMANY.replace(published_within_years=1))

        # Act
        self.run_job((5, "DE"), (6, "US"), model=FakeModel("A5"))

        # Assert
        self.assertEqual(
            self.lines(),
            [
                "Fewer people fit than you asked for. "
                "The tightest filter is last published."
            ],
        )

    def test_a_short_list_no_filter_is_the_cause_of_names_none(self):
        # Arrange: everyone found passes; the model wants nobody.
        # Act
        self.run_job((5, "DE"), (6, "DE"))

        # Assert
        self.assertEqual(self.lines(), ["Fewer people fit than you asked for."])

    def test_a_hand_removal_mid_pick_does_not_make_the_list_short(self):
        # Arrange: enough people fit; the recruiter removes one meanwhile.
        def remove():
            self.lists.remove_person(self.conversation, "A4")

        # Act
        self.run_job(
            (5, "DE"),
            (6, "DE"),
            (7, "US"),
            model=FakeModel("A5", "A6", on_pick=remove),
        )

        # Assert
        self.assertEqual(len(self.listed()), 3)
        self.assertEqual(self.lines(), [UPDATED_LINE])

    def test_a_hand_removal_before_the_reasons_does_not_make_it_short(self):
        # Arrange: enough people were put on the list.
        def remove():
            self.lists.remove_person(self.conversation, "A6")

        # Act
        self.run_job(
            (5, "DE"),
            (6, "DE"),
            (7, "US"),
            model=FakeModel("A5", "A6", on_reasons=remove),
        )

        # Assert
        self.assertEqual(len(self.listed()), 3)
        self.assertEqual(self.lines(), [UPDATED_LINE])

    def test_the_line_is_an_ordinary_message_with_no_execution(self):
        # Act
        self.run_job()

        # Assert
        message = AgentConversationMessage.objects.latest("sequence")
        self.assertEqual(message.role, "ASSISTANT")
        self.assertIsNone(message.generated_by_execution_id)
        self.assertTrue(message.is_active)
        self.conversation.refresh_from_db()
        self.assertEqual(self.conversation.next_chat_sequence, message.sequence + 1)

    def test_the_end_bumps_the_version_and_tells_the_page(self):
        # Arrange
        version = self.list.version

        # Act
        status = self.run_job((5, "DE"))

        # Assert
        self.assertEqual(status, "done")
        self.assertEqual(self.list.version, version + 1)
        self.events.publish.assert_called_once_with(
            self.conversation.id, None, "list_updated"
        )
        self.assertEqual(self.state(), {"status": "idle", "can_retry": False})

    def test_no_line_holds_a_number(self):
        # Act
        self.run_job((5, "DE"))
        self.apply(FRANCE)
        self.run_job(oa_client=FakePeople(fail=True))
        self.apply(GERMANY_OR_US)
        self.run_job((5, "DE"), model=FakeModel("A5"))

        # Assert
        self.assertEqual(len(self.lines()), 3)
        for line in self.lines():
            self.assertFalse(any(char.isdigit() for char in line))

    def test_the_log_has_the_wait_and_each_phase_and_no_names(self):
        # Arrange
        self.age(3)

        # Act
        with self.assertLogs(refill_job.logger, "INFO") as logs:
            self.run_job((5, "DE"), model=FakeModel("A5"))

        # Assert
        (line,) = [m for m in logs.output if "queued_ms" in m]
        self.assertRegex(
            line,
            rf"recruiting refill job {self.job_row.id}: done \(queued_ms=3\d\d\d, "
            r"search_ms=\d+, pick_ms=\d+, reasons_ms=\d+, added=1\)",
        )
        self.assertNotIn("Placeholder", " ".join(logs.output))

    def test_the_log_says_what_type_of_failure_each_phase_met(self):
        # Arrange
        def failing_reason(person):
            raise KeyError("Person5 Placeholder")

        runs = {
            "search call failed (ValueError)": {
                "run_calls": lambda calls, timeout: iter([ValueError("secret")])
            },
            "pick call failed (RuntimeError)": {
                "model": FakeModel(error=RuntimeError("secret"))
            },
            "reasons call failed (KeyError)": {
                "model": FakeModel("A5", reason=failing_reason)
            },
        }
        for expected, kwargs in runs.items():
            with self.subTest(failure=expected):
                # Act
                with self.assertLogs(refill_job.logger, "INFO") as logs:
                    self.run_job((5, "DE"), **kwargs)

                # Assert
                output = " ".join(logs.output)
                self.assertIn(expected, output)
                self.assertNotIn("secret", output)
                self.assertNotIn("Placeholder", output)
                self.retry()

    def test_the_task_runs_the_job(self):
        # Act
        with patch("research_ai.tasks.RecruitingRefillJobService") as service:
            service.return_value.run.return_value = "done"
            result = refill_recruiting_list_task(self.job_row.id)

        # Assert
        self.assertEqual(result, {"job_id": self.job_row.id, "status": "done"})
        self.assertEqual(refill_recruiting_list_task.queue, "agents")


class ThreadTests(RefillTestCase):
    def test_calls_run_side_by_side_and_what_each_raised_is_given(self):
        # Arrange
        barrier = threading.Barrier(2, timeout=5)
        error = ValueError("no")

        def meet():
            barrier.wait()
            return "met"

        def fail():
            barrier.wait()
            raise error

        # Act
        outcomes = list(run_in_threads([meet, fail], 5))

        # Assert
        self.assertCountEqual(outcomes, ["met", error])

    def test_calls_not_back_in_time_are_given_up_on(self):
        # Arrange
        release = threading.Event()
        self.addCleanup(release.set)
        started = time.monotonic()

        # Act
        outcomes = list(
            run_in_threads([lambda: "quick", lambda: release.wait(20)], 0.3)
        )

        # Assert
        self.assertEqual(outcomes, ["quick"])
        self.assertLess(time.monotonic() - started, 5)

    def test_with_no_time_nothing_runs(self):
        # Arrange
        call = Mock()

        # Act
        outcomes = list(run_in_threads([call], 0))

        # Assert
        self.assertEqual(outcomes, [])
        call.assert_not_called()


@override_settings(**MODEL_SETTINGS, RESEARCH_AI_RECRUITING_REFILL_JOB="extended")
class ConcurrentTests(TransactionTestCase):
    """What takes two connections: real threads, and a race for the list."""

    def setUp(self):
        user = make_user("recruiter", is_staff=True)
        service = RecruitingChatService()
        self.conversation = service.create_conversation(user, title="Chem")
        lists = RecruitingListService()
        lists.record_candidates(self.conversation, [located(1), located(2, "US")])
        lists.set_list(
            self.conversation,
            [{"openalex_id": "A1", "reason": "Fits."}],
            brief=BRIEF,
        )
        lists.save_searches(self.conversation, [SEARCH])
        with patch(JOB_DELAY):
            service.update_filters(self.conversation, GERMANY_OR_US.as_dict())
        self.job = RecruitingRefillJob.objects.get()

    def test_a_whole_job_on_real_threads(self):
        # Arrange
        turns = [
            tool_turn(
                "c1", SUBMIT_PICKS, {"picks": [{"openalex_id": "A2", "below": 0}]}
            ),
            tool_turn(
                "c2",
                SUBMIT_REASONS,
                {"reasons": [{"openalex_id": "A2", "reason": "Led it."}]},
            ),
        ]

        # Act
        status = RecruitingRefillJobService(
            model=RefillModel(
                provider_factory=lambda ref: FakeProvider([turns.pop(0)])
            ),
            oa_client=FakePeople((1, "DE"), (2, "US")),
            events=Mock(),
        ).run(self.job.id)

        # Assert
        self.assertEqual(status, "done")
        people = RecruitingListService().representation(self.conversation)["people"]
        self.assertEqual(
            [(p["openalex_id"], p["reason"]) for p in people],
            [("A2", "Led it."), ("A1", "Fits.")],
        )

    def test_a_write_waiting_on_the_message_that_cancels_the_job_is_refused(self):
        # Arrange
        writes = RefillListService()
        material = writes.material(self.job, ["A2"])
        cancelled = threading.Event()

        def send():
            try:
                with transaction.atomic(), patch(TURN_DELAY):
                    RecruitingChatService().submit_message(self.conversation, "Wait")
                    cancelled.set()
                    # The job's write starts now, and waits for the list.
                    time.sleep(0.5)
            finally:
                connection.close()

        sender = threading.Thread(target=send)

        # Act
        sender.start()
        self.assertTrue(cancelled.wait(10))
        placed = writes.place(self.job, material, [Pick("A2", 0)])
        sender.join(10)

        # Assert
        self.assertIsNone(placed)
        self.assertFalse(RecruitingListEntry.objects.filter(openalex_id="A2").exists())
        self.assertEqual(RecruitingRefillJob.objects.get().status, "cancelled")

    def race(self, write, recruiter, *, list_locked=False):
        """Run ``write`` (the list's lock and an insert under it) and
        ``recruiter`` (the conversation's lock, then the list's) so that each
        has its first lock before either goes on, if the order lets them; what
        each returned or raised.

        ``write`` is given what to call once it has inserted. It goes on when
        the recruiter's request has the conversation, or with ``list_locked``
        when that has the list's row too.
        """
        inserted, locked = threading.Event(), threading.Event()
        mark_full_access = RecruitingAccessService.mark_full_access
        outcomes = {}

        def wait_for_the_recruiter():
            inserted.set()
            # Times out when the recruiter's request has to wait, as it should.
            locked.wait(1)

        def mark(*args, **kwargs):
            # Called with the conversation locked, and the only thing before
            # the list's lock that may wait for the list's row.
            if not list_locked:
                locked.set()
            mark_full_access(*args, **kwargs)
            locked.set()

        def run(name, call):
            try:
                outcomes[name] = call()
            except Exception as exc:  # noqa: BLE001
                outcomes[name] = exc
            finally:
                connection.close()

        def recruit():
            inserted.wait(10)
            return recruiter()

        with (
            patch.object(
                RecruitingAccessService, "mark_full_access", staticmethod(mark)
            ),
            patch(TURN_DELAY),
            patch(JOB_DELAY),
        ):
            threads = [
                threading.Thread(
                    target=run, args=("write", lambda: write(wait_for_the_recruiter))
                ),
                threading.Thread(target=run, args=("recruiter", recruit)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
        return outcomes["write"], outcomes["recruiter"]

    def record(self, inserted):
        """The job keeps whom its searches found, up to just before commit."""
        lists = RecruitingListService()
        record = lists.record_candidates

        def record_then_wait(conversation, people):
            record(conversation, people)
            inserted()

        with patch.object(lists, "record_candidates", record_then_wait):
            return RefillListService(list_service=lists).record_candidates(
                self.job, [located(5)]
            )

    def test_keeping_candidates_never_deadlocks_with_a_message(self):
        # Act
        recorded, execution = self.race(
            self.record,
            lambda: RecruitingChatService().submit_message(self.conversation, "Wait"),
        )

        # Assert
        self.assertEqual(recorded, ["A5"])
        self.assertIsInstance(execution, AgentExecution)
        self.assertEqual(RecruitingRefillJob.objects.get().status, "cancelled")

    def test_keeping_candidates_never_deadlocks_with_apply(self):
        # Act
        recorded, result = self.race(
            self.record,
            lambda: RecruitingChatService().update_filters(
                self.conversation, GERMANY.as_dict()
            ),
        )

        # Assert
        self.assertEqual(recorded, ["A5"])
        self.assertIsInstance(result, dict)
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, "cancelled")

    def test_making_the_list_never_deadlocks_with_a_message(self):
        # Arrange: an agent turn's worker makes the chat's list, and the
        # recruiter writes.
        self.conversation.recruiting_list.delete()
        lists = RecruitingListService()

        def save(inserted):
            with transaction.atomic():
                lists.save_searches(self.conversation, [SEARCH])
                inserted()
            return "saved"

        # Act
        saved, execution = self.race(
            save,
            lambda: RecruitingChatService().submit_message(self.conversation, "Wait"),
        )

        # Assert
        self.assertEqual(saved, "saved")
        self.assertIsInstance(execution, AgentExecution)

    def test_an_email_lookup_never_deadlocks_with_apply_or_a_message(self):
        # Arrange: a lookup locks the account, then the list.
        requests = {
            "apply": lambda: RecruitingChatService().update_filters(
                self.conversation, GERMANY.as_dict()
            ),
            "message": lambda: RecruitingChatService().submit_message(
                self.conversation, "Wait"
            ),
        }

        def look_up(locked):
            with transaction.atomic():
                RecruitingRefillService.lock_account(self.conversation.user)
                locked()
                return RecruitingListService().begin_email_lookups(
                    self.conversation, ["A1"]
                )

        for name, request in requests.items():
            for mode in ("off", "extended"):
                with (
                    self.subTest(request=name, mode=mode),
                    override_settings(RESEARCH_AI_RECRUITING_REFILL_JOB=mode),
                ):
                    AgentExecution.objects.all().delete()
                    RecruitingList.objects.update(full_access_at=None)

                    # Act
                    looked_up, answer = self.race(look_up, request, list_locked=True)

                    # Assert
                    self.assertIsInstance(looked_up, tuple)
                    self.assertNotIsInstance(answer, Exception)
