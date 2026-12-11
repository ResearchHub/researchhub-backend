"""Fakes and a base test case for the recruiting refill tests."""

import re
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch

import requests
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from research_ai.models import (
    AgentConversationMessage,
    RecruitingList,
    RecruitingListEntry,
    RecruitingRefillJob,
)
from research_ai.services.recruiting_chat.filters import SearchFilters
from research_ai.services.recruiting_chat.list_service import RecruitingListService
from research_ai.services.recruiting_chat.refill_job import RecruitingRefillJobService
from research_ai.services.recruiting_chat.refill_list import Pick
from research_ai.services.recruiting_chat.refill_state import JOB_SECONDS
from research_ai.services.recruiting_chat.service import RecruitingChatService
from research_ai.services.usage_budget import BudgetStatus, UsageLimitExceededError
from research_ai.tests.recruiting_chat.test_recruiting_list_filters import (
    listed,
    located,
)

MODEL_SETTINGS = {
    "ANTHROPIC_AWS_WORKSPACE_ID": "ws-test",
    "AWS_REGION_NAME": "us-east-1",
    "OPENROUTER_API_KEY": "or-test",
}
TURN_DELAY = "research_ai.tasks.run_notebook_chat_turn_task.delay"
JOB_DELAY = "research_ai.tasks.refill_recruiting_list_task.delay"
ADMISSION = "research_ai.services.notebook_chat.service.atomic_turn_admission"
SPEND = "research_ai.services.recruiting_chat.refill_service.check_spend_admission"
NO_FILTERS = SearchFilters()
GERMANY = SearchFilters(countries=("DE",))
FRANCE = SearchFilters(countries=("FR",))
GERMANY_OR_US = SearchFilters(countries=("DE", "US"))
BRIEF = "Protein chemists who lead their papers; no lab heads; 4 wanted."
# Where everyone FakePeople returns worked before.
EARLIER = [
    {
        "institution": {
            "id": "https://openalex.org/I900",
            "display_name": "Earlier Institute",
            "lineage": ["https://openalex.org/I900"],
        },
        "years": [2012, 2011, 2010],
    }
]
SEARCH = {"description": "protein chemistry", "keywords": "protein", "max_people": 10}


def budget_spent():
    return UsageLimitExceededError(
        BudgetStatus(
            tier="privileged",
            daily_budget_microusd=1,
            spent_today_microusd=1,
            turns_used=0,
            turn_cap=None,
            resets_at=datetime(2026, 12, 1, tzinfo=UTC),
        )
    )


def make_user(name, **fields):
    return get_user_model().objects.create_user(
        username=f"{name}@researchhub_test.com",
        email=f"{name}@researchhub_test.com",
        **fields,
    )


def run_inline(calls, timeout):
    """``run_in_threads`` without threads: a thread has its own connection,
    which does not see the test's transaction."""
    for call in calls:
        try:
            yield call()
        except Exception as exc:  # noqa: BLE001
            yield exc


class FakePeople:
    """OpenAlex with the people given, each leading one paper, best first.

    ``people`` is a list of ``(index, country)``. ``fail`` makes every request
    raise; ``failing`` only the searches whose description contains it.
    """

    def __init__(self, *people, fail=False, failing=None):
        self.people = people
        self.fail = fail
        self.failing = failing
        self.searches = []

    def _get(self, path, filters=None):
        filters = dict(filters or {})
        if self.fail:
            raise requests.ConnectionError("unavailable")
        if path == "authors":
            return {"results": self._authors(filters["filter"], filters["select"])}
        if "search.semantic" not in filters:
            if self.failing and self.failing in filters.get("filter", ""):
                raise requests.ConnectionError("unavailable")
            return {"results": []}
        self.searches.append(filters["search.semantic"])
        if self.failing and self.failing in filters["search.semantic"]:
            raise requests.ConnectionError("unavailable")
        return {"results": [self._work(index) for index, _c in self.people]}

    @staticmethod
    def _work(index):
        return {
            "id": f"https://openalex.org/W{index}",
            "display_name": f"Paper {index}",
            "publication_year": 2024,
            "authorships": [
                {
                    "author": {
                        "id": f"https://openalex.org/A{index}",
                        "display_name": f"Person{index} Placeholder",
                    },
                    "author_position": "first",
                }
            ],
        }

    def _authors(self, value, select):
        ids = re.match(r"openalex:([A\d|]+)", value)[1].split("|")
        countries = {f"A{index}": country for index, country in self.people}
        return [
            {
                "id": f"https://openalex.org/{bare}",
                "display_name": f"Person{bare[1:]} Placeholder",
                "last_known_institutions": [
                    {
                        "id": f"https://openalex.org/I{bare[1:]}",
                        "display_name": f"Institute {bare[1:]}",
                        "country_code": countries[bare],
                        "type": "education",
                        "lineage": [f"https://openalex.org/I{bare[1:]}"],
                    }
                ],
                "counts_by_year": [{"year": 2024, "works_count": 1}],
                **({"affiliations": EARLIER} if "affiliations" in select else {}),
            }
            for bare in ids
            if bare in countries
        ]


class FakeModel:
    """Picks ``picks`` (ids, or ``(id, below)``) and writes ``Reason <id>.``.

    ``on_pick`` and ``on_reasons`` run when the model is asked, to change
    something mid-job. ``reason`` writes one person's reason, ``None`` for none.
    """

    def __init__(self, *picks, error=None, on_pick=None, on_reasons=None, reason=None):
        self.picks = picks
        self.error = error
        self.on_pick = on_pick
        self.on_reasons = on_reasons
        self.reason = reason or (lambda person: f"Reason {person['openalex_id']}.")
        self.materials = []
        self.asked = []

    def pick(self, conversation, material, at_work):
        self.materials.append(material)
        if self.on_pick:
            self.on_pick()
        if self.error:
            raise self.error
        return [
            Pick(*pick) if isinstance(pick, tuple) else Pick(pick, len(material.listed))
            for pick in self.picks
        ]

    def reasons(self, conversation, material, people, at_work):
        self.asked.append([person["openalex_id"] for person in people])
        if self.on_reasons:
            self.on_reasons()
        return {
            person["openalex_id"]: text
            for person in people
            if (text := self.reason(person)) is not None
        }


@override_settings(**MODEL_SETTINGS, RESEARCH_AI_RECRUITING_REFILL_JOB="extended")
class RefillTestCase(TestCase):
    """A list of A1 (US), A2 (DE), A3 (US) and A4 (DE), four people wanted, with
    a brief and one search saved. The recruiter is staff."""

    def setUp(self):
        self.user = make_user("recruiter", is_staff=True)
        self.conversation = self.service.create_conversation(self.user, title="Chem")
        self.lists = RecruitingListService()
        self.type("Hiring a protein chemist")
        self.put(located(1, "US"), located(2), located(3, "US"), located(4))
        self.lists.save_searches(self.conversation, [SEARCH])

    @property
    def service(self):
        # Not kept: a service cannot be pickled, so a failing subtest of a
        # parallel run could not report itself.
        return RecruitingChatService()

    def __getstate__(self):
        # So that a failing subtest of a parallel run can report itself.
        mocks = ("turn_delay", "job_delay", "model", "events")
        return {k: v for k, v in self.__dict__.items() if k not in mocks}

    # -- doing -----------------------------------------------------------------

    def type(self, text):
        """The recruiter types a message; no turn runs."""
        return self.service.engine.conversations.add_human_message(
            self.conversation, text
        )

    def put(self, *people, brief=BRIEF, wanted=4):
        """Find ``people`` and have the agent list exactly them."""
        self.lists.record_candidates(self.conversation, list(people))
        return self.lists.set_list(
            self.conversation,
            [
                {"openalex_id": p["openalex_id"], "reason": f"Why {p['openalex_id']}."}
                for p in people
            ],
            read_version=self.lists.read(self.conversation)["version"],
            brief=brief,
            wanted=wanted,
        )

    def apply(self, filters):
        """The recruiter's Apply; what became of the refill."""
        with (
            patch(TURN_DELAY) as turn,
            patch(JOB_DELAY) as job,
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = self.service.update_filters(self.conversation, filters.as_dict())
        self.turn_delay, self.job_delay = turn, job
        return result["refill"]

    def retry(self):
        with (
            patch(TURN_DELAY),
            patch(JOB_DELAY) as job,
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = self.service.retry_refill(self.conversation)
        self.job_delay = job
        return result["refill"]

    def send(self, text="Only lab heads please"):
        """The recruiter sends a message; its turn is queued."""
        with patch(TURN_DELAY), self.captureOnCommitCallbacks(execute=True):
            return self.service.submit_message(self.conversation, text)

    def end_turn(self, execution, status):
        type(execution).objects.filter(id=execution.id).update(status=status)

    def run_job(self, *people, model=None, job=None, **kwargs):
        """Run the latest job with ``people`` (``(index, country)``) in OpenAlex."""
        job = job or self.job()
        self.model = FakeModel() if model is None else model
        self.events = Mock()
        kwargs.setdefault("oa_client", FakePeople(*people))
        kwargs.setdefault("run_calls", run_inline)
        return RecruitingRefillJobService(
            model=self.model, events=self.events, **kwargs
        ).run(job.id)

    def age(self, seconds=JOB_SECONDS, job=None):
        """Make the latest job ``seconds`` old."""
        job = job or self.job()
        RecruitingRefillJob.objects.filter(id=job.id).update(
            started_at=job.started_at - timedelta(seconds=seconds)
        )

    # -- looking ---------------------------------------------------------------

    @property
    def list(self):
        return RecruitingList.objects.get(conversation=self.conversation)

    def job(self):
        return RecruitingRefillJob.objects.filter(
            recruiting_list__conversation=self.conversation
        ).latest("id")

    def jobs(self):
        return RecruitingRefillJob.objects.filter(
            recruiting_list__conversation=self.conversation
        ).count()

    def entry(self, openalex_id):
        return RecruitingListEntry.objects.get(
            recruiting_list__conversation=self.conversation, openalex_id=openalex_id
        )

    def listed(self):
        return listed(self.conversation)

    def saved_order(self):
        """Everyone's ids in the saved order, hidden people in brackets."""
        return [
            f"({entry.openalex_id})" if entry.is_hidden else entry.openalex_id
            for entry in self.list.entries.order_by("rank", "id")
        ]

    def state(self):
        """The list's ``refill``, as the API shows it."""
        return self.service.get_list(self.conversation)["refill"]

    def pending(self):
        """Whose reason the API says is on its way."""
        people = self.service.get_list(self.conversation)["people"]
        return [p["openalex_id"] for p in people if p["reason_pending"]]

    def lines(self):
        """The replies the server wrote into the chat."""
        return list(
            AgentConversationMessage.objects.filter(
                conversation=self.conversation,
                role=AgentConversationMessage.Role.ASSISTANT,
            )
            .order_by("sequence")
            .values_list("content", flat=True)
        )
