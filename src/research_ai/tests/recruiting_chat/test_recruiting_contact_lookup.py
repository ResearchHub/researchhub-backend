from unittest import TestCase as PlainTestCase
from unittest.mock import Mock

import httpx
from django.contrib.auth import get_user_model
from django.test import TestCase

from research_ai.models import LLMUsageEvent
from research_ai.services.agent.errors import ProviderError
from research_ai.services.agent.types import TurnUsage
from research_ai.services.recruiting_chat.contact_lookup import (
    FETCH_PAGE,
    FOUND,
    NOT_FOUND,
    SUBMIT,
    WEB_SEARCH,
    ContactLookupConfig,
    ContactLookupRefusedError,
    ContactLookupService,
    ContactQuery,
    Page,
    PageReader,
    PageUnavailableError,
    email_on_page,
    emails_in,
)
from research_ai.services.usage_budget.config import (
    RECRUITING_CONTACT_LOOKUP_FEATURE,
)
from research_ai.tests.agent.persistence_test_helpers import (
    FakeProvider,
    text_turn,
    tool_turn,
)

MODEL_REF = "claude_platform:claude-opus-5-5"
PROFILE_URL = "https://www.uni.example.edu/people/ash"
SNIPPET_URL = "https://lab.example.org/team"
PAPER_URL = "https://doi.org/10.1/paper"

QUERY = ContactQuery(
    openalex_id="A1",
    name="Ash Placeholder",
    institution="University Placeholder",
    orcid="0000-0000-0000-0001",
    papers=({"title": "Paper", "url": PAPER_URL, "corresponding": True},),
)


class FakeSearch:
    configured = True

    def __init__(self, results=None):
        self.results = results or []
        self.queries = []

    def search(self, query, *, count):
        self.queries.append(query)
        return self.results


class FakeReader:
    def __init__(self, pages=None):
        self.pages = pages or {}
        self.read_urls = []

    def read(self, url):
        self.read_urls.append(url)
        page = self.pages.get(url)
        if page is None:
            raise PageUnavailableError(f"Could not read {url}: HTTP 404")
        return page


class UsageReportingProvider(FakeProvider):
    def complete(self, **kwargs):
        turn = super().complete(**kwargs)
        if turn.usage is not None:
            kwargs["on_usage"](turn.usage)
        return turn


PROFILE_PAGE = Page(
    url=PROFILE_URL,
    title="Ash Placeholder | University Placeholder",
    text=(
        "Ash Placeholder, Professor of Chemistry.\n"
        "Contact: Ash.Placeholder@Uni.example.edu | Office 3.14\n"
        "Department office: chem-office@uni.example.edu"
    ),
)
SEARCH_RESULTS = [
    {
        "title": "Ash Placeholder - <strong>University</strong>",
        "url": PROFILE_URL,
        "description": "Professor of Chemistry at University Placeholder.",
    },
    {
        "title": "Lab team",
        "url": SNIPPET_URL,
        "description": "Ash Placeholder (PI), <strong>ash@lab.example.org</strong>",
    },
]


class ContactLookupServiceTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="recruiter@researchhub_test.com",
            email="recruiter@researchhub_test.com",
            is_staff=True,
        )
        self.search = FakeSearch(SEARCH_RESULTS)
        self.reader = FakeReader({PROFILE_URL: PROFILE_PAGE})

    def _service(self, turns, *, provider_class=FakeProvider, clock=None, **kwargs):
        self.provider = provider_class(turns)
        return ContactLookupService(
            search=self.search,
            reader=self.reader,
            provider_factory=lambda model_ref: self.provider,
            model_ref=MODEL_REF,
            **({"clock": clock} if clock else {}),
            **kwargs,
        )

    def _tool_results(self):
        """Each tool result the model was sent, in order."""
        return [
            block.content
            for messages in self.provider.calls
            for block in messages[-1].content
            if hasattr(block, "tool_use_id")
        ]

    def test_accepts_an_address_written_on_the_fetched_source_page(self):
        # Arrange
        service = self._service(
            [
                tool_turn("t1", WEB_SEARCH, {"query": "Ash Placeholder email"}),
                tool_turn("t2", FETCH_PAGE, {"url": PROFILE_URL}),
                tool_turn(
                    "t3",
                    SUBMIT,
                    {
                        "email": "ash.placeholder@uni.example.edu",
                        "source_url": PROFILE_URL,
                    },
                ),
            ]
        )

        # Act
        result = service.find(QUERY, user=self.user)

        # Assert: stored as written on the page.
        self.assertEqual(result.status, FOUND)
        self.assertEqual(result.email, "Ash.Placeholder@Uni.example.edu")
        self.assertEqual(result.source_url, PROFILE_URL)
        fetched = self._tool_results()[1]
        self.assertEqual(
            [item["email"] for item in fetched["emails"]],
            ["Ash.Placeholder@Uni.example.edu", "chem-office@uni.example.edu"],
        )

    def test_refuses_a_guessed_address_and_ends_not_found(self):
        # Arrange: a plausible pattern-built address the page never shows.
        guess = {"email": "a.placeholder@uni.example.edu", "source_url": PROFILE_URL}
        service = self._service(
            [
                tool_turn("t1", WEB_SEARCH, {"query": "Ash Placeholder"}),
                tool_turn("t2", FETCH_PAGE, {"url": PROFILE_URL}),
                tool_turn("t3", SUBMIT, guess),
                tool_turn("t4", SUBMIT, guess),
                text_turn("I could not find it."),
            ]
        )

        # Act
        result = service.find(QUERY, user=self.user)

        # Assert
        self.assertEqual(result.status, NOT_FOUND)
        self.assertEqual(result.email, "")
        refusals = self._tool_results()[2:]
        self.assertTrue(all("not written" in r["error"] for r in refusals))

    def test_an_address_must_be_on_the_page_named_as_its_source(self):
        # Arrange: on the profile page, but submitted with another page.
        service = self._service(
            [
                tool_turn("t1", WEB_SEARCH, {"query": "Ash Placeholder"}),
                tool_turn("t2", FETCH_PAGE, {"url": PROFILE_URL}),
                tool_turn(
                    "t3",
                    SUBMIT,
                    {
                        "email": "Ash.Placeholder@Uni.example.edu",
                        "source_url": SNIPPET_URL,
                    },
                ),
                text_turn("Done."),
            ]
        )

        # Act
        result = service.find(QUERY, user=self.user)

        # Assert
        self.assertEqual(result.status, NOT_FOUND)

    def test_accepts_an_address_in_a_search_result_attributed_to_its_url(self):
        # Arrange
        service = self._service(
            [
                tool_turn("t1", WEB_SEARCH, {"query": "Ash Placeholder lab"}),
                tool_turn(
                    "t2",
                    SUBMIT,
                    {"email": "ash@lab.example.org", "source_url": SNIPPET_URL},
                ),
            ]
        )

        # Act
        result = service.find(QUERY, user=self.user)

        # Assert
        self.assertEqual(
            (result.status, result.email, result.source_url),
            (FOUND, "ash@lab.example.org", SNIPPET_URL),
        )
        self.assertEqual(
            self._tool_results()[0]["results"][1]["snippet"],
            "Ash Placeholder (PI), ash@lab.example.org",
        )

    def test_nothing_found_is_a_normal_outcome(self):
        # Arrange
        service = self._service(
            [
                tool_turn("t1", WEB_SEARCH, {"query": "Ash Placeholder"}),
                tool_turn("t2", SUBMIT, {"email": None, "source_url": None}),
            ]
        )

        # Act
        result = service.find(QUERY, user=self.user)

        # Assert
        self.assertEqual(result.status, NOT_FOUND)

    def test_only_urls_the_lookup_has_seen_are_fetched(self):
        # Arrange
        service = self._service(
            [
                tool_turn("t1", FETCH_PAGE, {"url": "https://elsewhere.example/x"}),
                tool_turn("t2", FETCH_PAGE, {"url": PAPER_URL}),
                tool_turn("t3", SUBMIT, {}),
            ]
        )

        # Act
        service.find(QUERY, user=self.user)

        # Assert: the paper link was known from the start; the other was not.
        self.assertEqual(self.reader.read_urls, [PAPER_URL])
        self.assertIn("error", self._tool_results()[0])

    def test_searches_and_fetches_are_capped(self):
        # Arrange
        config = ContactLookupConfig(max_searches=1, max_fetches=1)
        service = self._service(
            [
                tool_turn("t1", WEB_SEARCH, {"query": "one"}),
                tool_turn("t2", WEB_SEARCH, {"query": "two"}),
                tool_turn("t3", FETCH_PAGE, {"url": PROFILE_URL}),
                tool_turn("t4", FETCH_PAGE, {"url": SNIPPET_URL}),
                tool_turn("t5", SUBMIT, {}),
            ],
            config=config,
        )

        # Act
        service.find(QUERY, user=self.user)

        # Assert
        self.assertEqual(self.search.queries, ["one"])
        self.assertEqual(self.reader.read_urls, [PROFILE_URL])

    def test_a_timeout_ends_not_found_without_another_model_call(self):
        # Arrange: past the hard deadline before the second model call.
        ticks = iter([0.0, 0.0, 500.0, 500.0, 500.0, 500.0])
        service = self._service(
            [
                tool_turn("t1", WEB_SEARCH, {"query": "Ash Placeholder"}),
                tool_turn("t2", SUBMIT, {}),
            ],
            clock=lambda: next(ticks, 500.0),
        )

        # Act
        result = service.find(QUERY, user=self.user)

        # Assert
        self.assertEqual(result.status, NOT_FOUND)
        self.assertEqual(len(self.provider.calls), 1)

    def test_a_provider_error_ends_not_found(self):
        # Arrange
        service = self._service([ProviderError("upstream down", retryable=False)])

        # Act
        result = service.find(QUERY, user=self.user)

        # Assert
        self.assertEqual(result.status, NOT_FOUND)

    def test_no_model_call_without_web_search(self):
        # Arrange
        self.search.configured = False
        service = self._service([tool_turn("t1", SUBMIT, {})])

        # Act
        result = service.find(QUERY, user=self.user)

        # Assert
        self.assertEqual(result.status, NOT_FOUND)
        self.assertEqual(self.provider.calls, [])

    def test_spend_is_recorded_under_the_lookup_feature(self):
        # Arrange
        usage = TurnUsage(input_tokens=2000, output_tokens=200)
        service = self._service(
            [
                tool_turn("t1", WEB_SEARCH, {"query": "x"}, usage=usage),
                tool_turn("t2", SUBMIT, {}, usage=usage),
            ],
            provider_class=UsageReportingProvider,
        )

        # Act
        service.find(QUERY, user=self.user)

        # Assert
        events = LLMUsageEvent.objects.filter(user=self.user)
        self.assertEqual(events.count(), 2)
        self.assertEqual(
            set(events.values_list("feature", flat=True)),
            {RECRUITING_CONTACT_LOOKUP_FEATURE},
        )
        self.assertTrue(all(event.cost_microusd > 0 for event in events))
        self.assertTrue(all(event.execution_id is None for event in events))

    def test_a_spent_budget_refuses_the_lookup_before_any_call(self):
        # Arrange
        LLMUsageEvent.objects.create(
            user=self.user,
            feature="recruiting_chat",
            provider="claude_platform",
            model="claude-opus-5-5",
            cost_microusd=200_000_000,
        )
        service = self._service([tool_turn("t1", SUBMIT, {})])

        # Act / Assert
        with self.assertRaises(ContactLookupRefusedError):
            service.find(QUERY, user=self.user)
        self.assertEqual(self.provider.calls, [])

    def test_a_budget_spent_during_the_lookup_refuses_it(self):
        # Arrange: the first call's spend exhausts the budget.
        usage = TurnUsage(input_tokens=60_000_000, output_tokens=0)
        service = self._service(
            [
                tool_turn("t1", WEB_SEARCH, {"query": "x"}, usage=usage),
                tool_turn("t2", SUBMIT, {}),
            ],
            provider_class=UsageReportingProvider,
        )

        # Act / Assert
        with self.assertRaises(ContactLookupRefusedError):
            service.find(QUERY, user=self.user)
        self.assertEqual(len(self.provider.calls), 1)


class EmailMatchingTests(PlainTestCase):
    def test_email_on_page_returns_the_address_as_written(self):
        self.assertEqual(
            email_on_page("ash@uni.example.edu", "Mail ASH@Uni.Example.edu."),
            "ASH@Uni.Example.edu",
        )

    def test_email_on_page_matches_whole_addresses_only(self):
        for text in (
            "xash@uni.example.edu",
            "ash@uni.example.edu.au",
            "ash@uni.example.edu-online.org",
            "ash at uni dot example dot edu",
            "",
        ):
            with self.subTest(text=text):
                self.assertIsNone(email_on_page("ash@uni.example.edu", text))

    def test_email_on_page_refuses_what_is_not_an_address(self):
        self.assertIsNone(email_on_page("not an address", "not an address"))

    def test_emails_in_skips_asset_names_and_duplicates(self):
        self.assertEqual(
            emails_in("a@x.org, logo@2x.png, A@X.org; b@y.org."),
            ["a@x.org", "b@y.org"],
        )


class PageReaderTests(PlainTestCase):
    def _reader(self, handler, fallback=None):
        return PageReader(
            http=httpx.Client(transport=httpx.MockTransport(handler)),
            fallback=fallback or Mock(configured=False),
        )

    def test_reads_html_and_keeps_mailto_links_from_the_footer(self):
        # Arrange
        body = (
            b"<html><head><title>Ash</title></head><body><main><p>Ash "
            b"Placeholder, Professor.</p></main><footer><a "
            b'href="mailto:ash%40uni.example.edu">Email</a></footer></body></html>'
        )

        def handler(request):
            headers = {"content-type": "text/html"}
            return httpx.Response(200, headers=headers, content=body)

        # Act
        page = self._reader(handler).read(PROFILE_URL)

        # Assert
        self.assertEqual(page.title, "Ash")
        self.assertIn("Ash Placeholder, Professor.", page.text)
        self.assertIn("ash@uni.example.edu", page.text)

    def test_follows_a_redirect(self):
        # Arrange
        def handler(request):
            if request.url.path == "/old":
                return httpx.Response(301, headers={"location": "/new"})
            return httpx.Response(
                200, headers={"content-type": "text/plain"}, content=b"ash@x.org"
            )

        # Act
        page = self._reader(handler).read("https://uni.example.edu/old")

        # Assert
        self.assertEqual(page.text, "ash@x.org")

    def test_falls_back_to_exa_when_the_direct_request_fails(self):
        # Arrange
        fallback = Mock(configured=True)
        fallback.text.return_value = ("Title", "Corresponding author: ash@x.org")

        def handler(request):
            return httpx.Response(403)

        # Act
        page = self._reader(handler, fallback).read(PAPER_URL)

        # Assert
        self.assertEqual(page.text, "Corresponding author: ash@x.org")

    def test_reports_an_unreadable_page(self):
        # Arrange
        def handler(request):
            return httpx.Response(200, headers={"content-type": "application/pdf"})

        reader = self._reader(handler)

        # Act / Assert
        with self.assertRaises(PageUnavailableError):
            reader.read(PAPER_URL)

    def test_refuses_a_url_that_is_not_http(self):
        # Arrange
        reader = self._reader(lambda request: httpx.Response(200))

        # Act / Assert
        with self.assertRaises(PageUnavailableError):
            reader.read("file:///etc/passwd")
