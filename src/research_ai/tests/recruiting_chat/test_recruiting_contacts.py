import csv
import io
import threading
import time
from datetime import timedelta
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APITestCase

from research_ai.models import LLMUsageEvent, RecruitingList, RecruitingListEntry
from research_ai.services.notebook_chat.events import ConversationEventPublisher
from research_ai.services.notebook_chat.workflows import WorkflowTurn
from research_ai.services.recruiting_chat.contact_lookup import (
    FOUND,
    NOT_FOUND,
    ContactLookupRefusedError,
    ContactLookupService,
    ContactResult,
)
from research_ai.services.recruiting_chat.contact_service import (
    MAX_ACTIVE_LOOKUPS_PER_USER,
    EmailLookupBusyError,
    RecruitingContactService,
)
from research_ai.services.recruiting_chat.contact_tools import (
    FIND_EMAILS,
    RecruitingContactToolset,
)
from research_ai.services.recruiting_chat.list_service import (
    CSV_HEADER,
    RecruitingListService,
)
from research_ai.services.recruiting_chat.service import RecruitingChatService
from research_ai.services.recruiting_chat.workflow import RecruitingWorkflow
from research_ai.tasks import find_recruiting_email_task
from research_ai.tests.recruiting_chat.helpers import onboard_recruiter

CHATS_URL = "/api/research_ai/recruiting/chats/"
SOURCE = "https://www.uni.example.edu/people/"
LINKEDIN = "https://www.linkedin.com/in/person-placeholder"


def _user(name, **fields):
    return get_user_model().objects.create_user(
        username=f"{name}@researchhub_test.com",
        email=f"{name}@researchhub_test.com",
        password="password",
        **fields,
    )


def _person(index):
    return {
        "openalex_id": f"A{index}",
        "name": f"Person{index} Placeholder",
        "institution": "University Placeholder",
        "orcid": f"0000-0000-0000-000{index}",
        "matched_works": [
            {"title": f"Paper {index}", "url": f"https://doi.org/10.1/{index}"},
            {
                "title": f"Led {index}",
                "url": f"https://doi.org/10.2/{index}",
                "corresponding": True,
            },
        ],
    }


def _listed(user, *indexes):
    conversation = RecruitingChatService().create_conversation(user)
    lists = RecruitingListService()
    lists.record_candidates(conversation, [_person(i) for i in indexes])
    lists.set_list(
        conversation,
        [{"openalex_id": f"A{i}", "reason": f"Reason {i}."} for i in indexes],
    )
    return conversation


def _entry(conversation, openalex_id):
    return RecruitingListEntry.objects.get(
        recruiting_list__conversation=conversation, openalex_id=openalex_id
    )


def _version(conversation):
    return RecruitingList.objects.get(conversation=conversation).version


class FakeLookup:
    """Answers by OpenAlex id; tracks how many lookups ran at once."""

    def __init__(self, answers=None, delay=0.0):
        self.answers = answers or {}
        self.delay = delay
        self.queries = []
        self.running = 0
        self.most_at_once = 0
        self._lock = threading.Lock()

    def find(self, query, *, user):
        with self._lock:
            self.queries.append(query)
            self.running += 1
            self.most_at_once = max(self.most_at_once, self.running)
        try:
            time.sleep(self.delay)
            answer = self.answers.get(query.openalex_id, ContactResult(NOT_FOUND))
            if isinstance(answer, BaseException):
                raise answer
            return answer
        finally:
            with self._lock:
                self.running -= 1


def _found(openalex_id):
    return ContactResult(
        FOUND, email=f"{openalex_id.lower()}@uni.example.edu", source_url=SOURCE
    )


class RecruitingContactServiceTests(TestCase):
    def setUp(self):
        self.user = _user("recruiter", is_staff=True)
        self.conversation = _listed(self.user, 1, 2, 3)
        self.events = Mock()
        self.enqueue = Mock()

    def _service(self, lookup=None, **kwargs):
        return RecruitingContactService(
            lookup=lookup or FakeLookup(),
            events=self.events,
            enqueue=self.enqueue,
            **kwargs,
        )

    # -- one person ------------------------------------------------------------

    def test_request_marks_searching_queues_and_returns_the_person(self):
        # Arrange
        before = _version(self.conversation)

        # Act
        person = self._service().request_lookup(self.conversation, "A1")

        # Assert
        entry = _entry(self.conversation, "A1")
        self.assertEqual(person["email_status"], "searching")
        self.assertEqual(person["openalex_id"], "A1")
        self.assertEqual(entry.email_status, "searching")
        self.enqueue.assert_called_once_with(entry.id)
        self.assertEqual(_version(self.conversation), before + 1)
        self.events.publish.assert_called_once_with(
            self.conversation.id, None, "list_updated"
        )

    def test_a_person_already_searching_is_not_queued_again(self):
        # Arrange
        service = self._service()
        service.request_lookup(self.conversation, "A1")

        # Act
        person = service.request_lookup(self.conversation, "A1")

        # Assert
        self.assertEqual(person["email_status"], "searching")
        self.assertEqual(self.enqueue.call_count, 1)

    def test_a_lookup_searching_for_too_long_is_queued_again(self):
        # Arrange
        service = self._service()
        service.request_lookup(self.conversation, "A1")
        RecruitingListEntry.objects.filter(openalex_id="A1").update(
            email_checked_at=timezone.now() - timedelta(hours=1)
        )

        # Act
        service.request_lookup(self.conversation, "A1")

        # Assert
        self.assertEqual(self.enqueue.call_count, 2)

    def test_a_user_may_have_only_so_many_lookups_running(self):
        # Arrange: a full set running across two chats.
        cap = MAX_ACTIVE_LOOKUPS_PER_USER
        busy = _listed(self.user, *range(1, cap + 1))
        service = self._service()
        service.request_lookup(self.conversation, "A1")
        for index in range(1, cap):
            service.request_lookup(busy, f"A{index}")
        calls = self.enqueue.call_count

        # Act / Assert: one more is refused and not marked searching.
        with self.assertRaises(EmailLookupBusyError):
            service.request_lookup(busy, f"A{cap}")
        self.assertEqual(_entry(busy, f"A{cap}").email_status, "none")
        # Asking again for a person already searching is still answered.
        person = service.request_lookup(self.conversation, "A1")
        self.assertEqual(person["email_status"], "searching")
        self.assertEqual(self.enqueue.call_count, calls)
        # A lookup searching for too long no longer counts.
        RecruitingListEntry.objects.filter(
            recruiting_list__conversation=busy, openalex_id="A1"
        ).update(email_checked_at=timezone.now() - timedelta(hours=1))
        service.request_lookup(busy, f"A{cap}")
        self.assertEqual(self.enqueue.call_count, calls + 1)

    def test_a_person_not_on_the_list_is_none(self):
        # Act / Assert
        for openalex_id in ("A9", "not-an-id"):
            with self.subTest(openalex_id=openalex_id):
                self.assertIsNone(
                    self._service().request_lookup(self.conversation, openalex_id)
                )
        self.enqueue.assert_not_called()

    def test_a_queue_failure_leaves_not_found(self):
        # Arrange
        self.enqueue.side_effect = RuntimeError("broker down")

        # Act
        person = self._service().request_lookup(self.conversation, "A1")

        # Assert
        self.assertEqual(person["email_status"], "not_found")
        self.assertEqual(_entry(self.conversation, "A1").email_status, "not_found")

    def test_run_lookup_stores_the_result_and_bumps_the_version(self):
        # Arrange
        service = self._service(FakeLookup({"A1": _found("A1")}))
        service.request_lookup(self.conversation, "A1")
        entry = _entry(self.conversation, "A1")
        before = _version(self.conversation)
        self.events.reset_mock()

        # Act
        status = service.run_lookup(entry.id)

        # Assert
        entry.refresh_from_db()
        self.assertEqual(status, "found")
        self.assertEqual(
            (entry.email_status, entry.email, entry.email_source_url),
            ("found", "a1@uni.example.edu", SOURCE),
        )
        self.assertIsNotNone(entry.email_checked_at)
        self.assertEqual(_version(self.conversation), before + 1)
        self.events.publish.assert_called_once_with(
            self.conversation.id, None, "list_updated"
        )

    def test_run_lookup_passes_the_person_with_corresponding_papers_first(self):
        # Arrange
        lookup = FakeLookup()
        service = self._service(lookup)
        service.request_lookup(self.conversation, "A2")

        # Act
        service.run_lookup(_entry(self.conversation, "A2").id)

        # Assert
        query = lookup.queries[0]
        self.assertEqual(query.name, "Person2 Placeholder")
        self.assertEqual(query.orcid, "0000-0000-0000-0002")
        self.assertEqual(query.papers[0]["url"], "https://doi.org/10.2/2")
        self.assertTrue(query.papers[0]["corresponding"])

    def test_a_failing_lookup_leaves_not_found_not_searching(self):
        # Arrange
        service = self._service(FakeLookup({"A1": RuntimeError("boom")}))
        service.request_lookup(self.conversation, "A1")

        # Act
        status = service.run_lookup(_entry(self.conversation, "A1").id)

        # Assert
        self.assertEqual(status, "not_found")
        self.assertEqual(_entry(self.conversation, "A1").email_status, "not_found")

    def test_a_refused_lookup_keeps_an_address_found_earlier(self):
        # Arrange
        service = self._service(FakeLookup({"A1": _found("A1")}))
        service.request_lookup(self.conversation, "A1")
        service.run_lookup(_entry(self.conversation, "A1").id)
        refusing = self._service(FakeLookup({"A1": ContactLookupRefusedError()}))
        refusing.request_lookup(self.conversation, "A1")

        # Act
        refusing.run_lookup(_entry(self.conversation, "A1").id)

        # Assert
        entry = _entry(self.conversation, "A1")
        self.assertEqual(
            (entry.email_status, entry.email), ("found", "a1@uni.example.edu")
        )

    def test_run_lookup_stores_a_linkedin_profile_found_without_an_address(self):
        # Arrange
        answer = ContactResult(
            NOT_FOUND, linkedin_url=LINKEDIN, linkedin_source_url=SOURCE
        )
        service = self._service(FakeLookup({"A1": answer}))
        service.request_lookup(self.conversation, "A1")

        # Act
        service.run_lookup(_entry(self.conversation, "A1").id)

        # Assert
        entry = _entry(self.conversation, "A1")
        self.assertEqual(
            (
                entry.email_status,
                entry.email,
                entry.linkedin_url,
                entry.linkedin_source_url,
            ),
            ("not_found", "", LINKEDIN, SOURCE),
        )

    def test_a_lookup_that_ran_replaces_the_linkedin_profile_a_refused_one_keeps_it(
        self,
    ):
        # Arrange
        first = ContactResult(
            FOUND, email="a1@x.org", source_url=SOURCE, linkedin_url=LINKEDIN
        )
        service = self._service(FakeLookup({"A1": first}))
        service.request_lookup(self.conversation, "A1")
        service.run_lookup(_entry(self.conversation, "A1").id)
        refusing = self._service(FakeLookup({"A1": ContactLookupRefusedError()}))
        refusing.request_lookup(self.conversation, "A1")
        refusing.run_lookup(_entry(self.conversation, "A1").id)
        kept = _entry(self.conversation, "A1").linkedin_url
        empty = self._service(FakeLookup({"A1": ContactResult(NOT_FOUND)}))
        empty.request_lookup(self.conversation, "A1")

        # Act
        empty.run_lookup(_entry(self.conversation, "A1").id)

        # Assert
        self.assertEqual(kept, LINKEDIN)
        self.assertEqual(_entry(self.conversation, "A1").linkedin_url, "")

    def test_find_emails_reports_linkedin_profiles_found(self):
        # Arrange
        answer = ContactResult(NOT_FOUND, linkedin_url=LINKEDIN)
        service = self._service(FakeLookup({"A1": answer, "A2": _found("A2")}))

        # Act
        result = service.find_emails(self.conversation, ["A1", "A2"])

        # Assert
        self.assertEqual((result["found"], result["linkedin_found"]), (1, 1))

    def test_run_lookup_ignores_an_entry_not_searching(self):
        # Act
        status = self._service().run_lookup(_entry(self.conversation, "A1").id)

        # Assert
        self.assertIsNone(status)
        self.assertEqual(_entry(self.conversation, "A1").email_status, "none")

    def test_request_is_refused_when_the_budget_is_spent(self):
        # Arrange
        from research_ai.services.usage_budget import UsageLimitExceededError

        LLMUsageEvent.objects.create(
            user=self.user,
            feature="recruiting_chat",
            provider="claude_platform",
            model="claude-opus-5-5",
            cost_microusd=200_000_000,
        )

        # Act / Assert
        with self.assertRaises(UsageLimitExceededError):
            self._service().request_lookup(self.conversation, "A1")
        self.assertEqual(_entry(self.conversation, "A1").email_status, "none")

    # -- several people (the agent tool) -----------------------------------

    def test_find_emails_looks_up_listed_people_and_stores_the_results(self):
        # Arrange
        lookup = FakeLookup({"A1": _found("A1"), "A3": RuntimeError("down")})
        before = _version(self.conversation)

        # Act
        result = self._service(lookup).find_emails(
            self.conversation, ["A1", "A2", "A3", "A9", "bogus", "A1"]
        )

        # Assert
        self.assertEqual(result["found"], 1)
        self.assertEqual(result["not_found"], 2)
        self.assertEqual(
            [(p["openalex_id"], p["email_status"]) for p in result["people"]],
            [
                ("A1", "found"),
                ("A2", "not_found"),
                ("A3", "not_found"),
                ("A9", "not_on_list"),
                ("bogus", "not_on_list"),
            ],
        )
        self.assertEqual(result["people"][0]["name"], "Person1 Placeholder")
        self.assertNotIn("a1@uni.example.edu", str(result))
        self.assertEqual(_entry(self.conversation, "A1").email, "a1@uni.example.edu")
        self.assertEqual(_entry(self.conversation, "A3").email_status, "not_found")
        # Marked searching, then the results stored.
        self.assertEqual(_version(self.conversation), before + 2)
        self.assertEqual(self.events.publish.call_count, 2)

    def test_find_emails_skips_people_already_found(self):
        # Arrange
        self._service(FakeLookup({"A1": _found("A1")})).find_emails(
            self.conversation, ["A1"]
        )
        lookup = FakeLookup()

        # Act
        result = self._service(lookup).find_emails(self.conversation, ["A1", "A2"])

        # Assert
        self.assertEqual([q.openalex_id for q in lookup.queries], ["A2"])
        self.assertEqual(result["people"][0]["email_status"], "found")

    def test_find_emails_takes_at_most_25_per_call(self):
        # Arrange
        ids = [f"A{i}" for i in range(1, 31)]

        # Act
        result = self._service().find_emails(self.conversation, ids)

        # Assert
        self.assertEqual(len(result["people"]), 25)
        self.assertIn("At most 25", result["notes"][0])

    def test_find_emails_bounds_its_parallelism(self):
        # Arrange
        conversation = _listed(self.user, *range(1, 7))
        lookup = FakeLookup(delay=0.05)

        # Act
        self._service(lookup, max_parallel=2).find_emails(
            conversation, [f"A{i}" for i in range(1, 7)]
        )

        # Assert
        self.assertEqual(len(lookup.queries), 6)
        self.assertLessEqual(lookup.most_at_once, 2)
        self.assertGreater(lookup.most_at_once, 1)

    def test_find_emails_reports_lookups_the_budget_refused(self):
        # Arrange
        lookup = FakeLookup({"A1": ContactLookupRefusedError()})

        # Act
        result = self._service(lookup).find_emails(self.conversation, ["A1"])

        # Assert
        self.assertEqual(result["people"][0]["email_status"], "none")
        self.assertIn("budget", result["notes"][0])
        self.assertEqual(_entry(self.conversation, "A1").email_status, "none")

    def test_find_emails_refuses_a_bad_argument(self):
        # Act / Assert
        for value in (None, [], "A1"):
            with self.subTest(value=value):
                self.assertIn(
                    "error", self._service().find_emails(self.conversation, value)
                )

    def test_the_tool_reports_a_failure_instead_of_raising(self):
        # Arrange
        contacts = Mock()
        contacts.find_emails.side_effect = RuntimeError("boom")
        tool = RecruitingContactToolset(
            conversation=self.conversation, contact_service=contacts
        ).build_tools()[0]

        # Act
        result = tool.handler({"openalex_ids": ["A1"]})

        # Assert
        self.assertEqual(tool.name, FIND_EMAILS)
        self.assertEqual(
            tool.input_schema["properties"]["openalex_ids"]["maxItems"], 25
        )
        self.assertIn("error", result)

    # -- the task ----------------------------------------------------------------

    def test_the_task_stores_the_result_bumps_the_version_and_publishes(self):
        # Arrange
        RecruitingListService().begin_email_lookups(self.conversation, ["A1"])
        entry = _entry(self.conversation, "A1")
        before = _version(self.conversation)

        # Act
        with (
            patch.object(
                ContactLookupService, "find", return_value=_found("A1")
            ) as find,
            patch.object(ConversationEventPublisher, "publish") as publish,
        ):
            result = find_recruiting_email_task(entry.id)

        # Assert
        entry.refresh_from_db()
        self.assertEqual(result, {"entry_id": entry.id, "status": "found"})
        self.assertEqual(find.call_args.kwargs["user"], self.user)
        self.assertEqual(entry.email, "a1@uni.example.edu")
        self.assertEqual(entry.email_source_url, SOURCE)
        self.assertEqual(_version(self.conversation), before + 1)
        publish.assert_called_once_with(self.conversation.id, None, "list_updated")


class RecruitingListEmailFieldsTests(TestCase):
    def setUp(self):
        self.user = _user("recruiter", is_staff=True)
        self.conversation = _listed(self.user, 1, 2)
        answer = ContactResult(
            FOUND,
            email="a1@uni.example.edu",
            source_url=SOURCE,
            linkedin_url=LINKEDIN,
            linkedin_source_url=SOURCE,
        )
        RecruitingContactService(
            lookup=FakeLookup({"A1": answer}), events=Mock()
        ).find_emails(self.conversation, ["A1"])
        self.lists = RecruitingListService()

    def test_every_person_object_carries_the_email_fields(self):
        # Act
        people = self.lists.representation(self.conversation)["people"]

        # Assert
        self.assertEqual(
            [(p["email"], p["email_source_url"], p["email_status"]) for p in people],
            [("a1@uni.example.edu", SOURCE, "found"), ("", "", "none")],
        )

    def test_every_person_object_carries_the_linkedin_fields(self):
        # Act
        people = self.lists.representation(self.conversation)["people"]

        # Assert
        self.assertEqual(
            [(p["linkedin_url"], p["linkedin_source_url"]) for p in people],
            [(LINKEDIN, SOURCE), ("", "")],
        )

    def test_read_list_includes_each_persons_email_and_status(self):
        # Act
        people = self.lists.read(self.conversation)["people"]

        # Assert
        self.assertEqual(
            [(p["email"], p["email_status"]) for p in people],
            [("a1@uni.example.edu", "found"), ("", "none")],
        )

    def test_csv_has_email_columns_after_orcid(self):
        # Act
        rows = list(csv.reader(io.StringIO(self.lists.export_csv(self.conversation))))

        # Assert
        orcid = CSV_HEADER.index("ORCID")
        self.assertEqual(CSV_HEADER[orcid + 1 : orcid + 3], ["Email", "Email source"])
        self.assertEqual(rows[0], CSV_HEADER)
        self.assertEqual(
            rows[1][orcid : orcid + 3],
            ["0000-0000-0000-0001", "a1@uni.example.edu", SOURCE],
        )
        self.assertEqual(rows[2][orcid + 1 : orcid + 3], ["", ""])

    def test_csv_has_linkedin_columns_after_the_email_source(self):
        # Act
        rows = list(csv.reader(io.StringIO(self.lists.export_csv(self.conversation))))

        # Assert
        start = CSV_HEADER.index("Email source") + 1
        self.assertEqual(CSV_HEADER[start : start + 2], ["LinkedIn", "LinkedIn source"])
        self.assertEqual(rows[1][start : start + 2], [LINKEDIN, SOURCE])
        self.assertEqual(rows[2][start : start + 2], ["", ""])


class RecruitingWorkflowEmailToolTests(TestCase):
    def _tool_names(self, user):
        conversation = RecruitingChatService().create_conversation(user)
        empty = Mock()
        empty.build_tools.return_value = []
        workflow = RecruitingWorkflow(
            people_search_toolset_factory=lambda **kwargs: empty
        )
        toolset = workflow.build_toolset(
            WorkflowTurn(
                conversation=conversation,
                oa_client=Mock(),
                attachment_toolset=empty,
                web_fetch_toolset=empty,
                native_tool_names=frozenset(),
            )
        )
        return toolset.names

    def test_find_emails_is_offered_only_to_extended_users(self):
        # Arrange
        from research_ai.services.usage_budget import grant_invited_tier

        invited = _user("invited")
        grant_invited_tier(invited)
        cases = (
            (_user("staff", is_staff=True), True),
            (invited, True),
            (_user("default"), False),
        )
        for user, offered in cases:
            with self.subTest(user=user.email):
                # Act
                names = self._tool_names(user)

                # Assert
                self.assertEqual(FIND_EMAILS in names, offered)
                self.assertIn("read_list", names)


class RecruitingEmailViewTests(APITestCase):
    def setUp(self):
        self.owner = _user("owner", is_staff=True)
        onboard_recruiter(self.owner)
        self.conversation = _listed(self.owner, 1, 2)

    def _url(self, openalex_id, conversation=None):
        conversation_id = (conversation or self.conversation).id
        return f"{CHATS_URL}{conversation_id}/list/people/{openalex_id}/email/"

    def _post(self, openalex_id, **kwargs):
        with patch("research_ai.tasks.find_recruiting_email_task.delay") as delay:
            response = self.client.post(self._url(openalex_id, **kwargs))
        return response, delay

    def test_queues_a_lookup_and_returns_202_with_the_person(self):
        # Arrange
        self.client.force_authenticate(self.owner)

        # Act
        response, delay = self._post("A1")

        # Assert
        self.assertEqual(response.status_code, 202)
        body = response.json()
        self.assertEqual(body["openalex_id"], "A1")
        self.assertEqual(body["email_status"], "searching")
        self.assertEqual(body["email"], "")
        self.assertEqual(body["email_source_url"], "")
        delay.assert_called_once_with(_entry(self.conversation, "A1").id)

    def test_a_person_already_searching_is_202_without_queueing(self):
        # Arrange
        self.client.force_authenticate(self.owner)
        self._post("A1")

        # Act
        response, delay = self._post("A1")

        # Assert
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["email_status"], "searching")
        delay.assert_not_called()

    def test_a_person_not_on_the_list_is_404(self):
        # Arrange
        self.client.force_authenticate(self.owner)

        # Act
        response, delay = self._post("A9")

        # Assert
        self.assertEqual(response.status_code, 404)
        delay.assert_not_called()

    def test_someone_elses_chat_is_404(self):
        # Arrange
        other = _user("other", is_staff=True)
        onboard_recruiter(other)
        self.client.force_authenticate(other)

        # Act
        response, _delay = self._post("A1")

        # Assert
        self.assertEqual(response.status_code, 404)

    def test_an_account_without_a_pass_is_refused(self):
        # Arrange
        regular = _user("regular")
        onboard_recruiter(regular)
        conversation = _listed(regular, 1)
        self.client.force_authenticate(regular)

        # Act
        response, delay = self._post("A1", conversation=conversation)

        # Assert
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            response.json(),
            {
                "detail": "Email lookup comes with the Scientist Finder pass.",
                "code": "recruiting_pass_required",
            },
        )
        delay.assert_not_called()

    def test_an_account_that_has_not_onboarded_gets_the_onboarding_code(self):
        # Arrange
        self.client.force_authenticate(_user("new_staff", is_staff=True))

        # Act
        response, _delay = self._post("A1")

        # Assert
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "recruiting_onboarding_required")

    def test_too_many_lookups_running_is_429(self):
        # Arrange
        self.client.force_authenticate(self.owner)

        # Act
        with patch.object(
            RecruitingContactService,
            "request_lookup",
            side_effect=EmailLookupBusyError("busy"),
        ):
            response, delay = self._post("A1")

        # Assert
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["code"], "email_lookup_busy")
        delay.assert_not_called()

    def test_a_spent_budget_is_429(self):
        # Arrange
        LLMUsageEvent.objects.create(
            user=self.owner,
            feature="recruiting_chat",
            provider="claude_platform",
            model="claude-opus-5-5",
            cost_microusd=200_000_000,
        )
        self.client.force_authenticate(self.owner)

        # Act
        response, delay = self._post("A1")

        # Assert
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["code"], "usage_limit_exceeded")
        delay.assert_not_called()
