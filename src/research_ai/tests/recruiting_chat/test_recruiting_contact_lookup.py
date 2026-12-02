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
    PageDeniedError,
    PageReader,
    PageUnavailableError,
    denied,
    email_on_page,
    emails_in,
)
from research_ai.services.recruiting_chat.linkedin import (
    linkedin_profile,
    names_person,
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
LINKEDIN = "https://www.linkedin.com/in/ash-placeholder-1a2b3c"
OTHER_LINKEDIN = "https://www.linkedin.com/in/ash-placeholder-99"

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

    def test_keeps_a_linkedin_profile_the_persons_page_links_to(self):
        # Arrange
        self.reader.pages[PROFILE_URL] = Page(
            url=PROFILE_URL,
            title=PROFILE_PAGE.title,
            text=f"{PROFILE_PAGE.text}\n[LinkedIn](https://uk.linkedin.com/in/Ash-Placeholder-1a2b3c/)",
        )
        service = self._service(
            [
                tool_turn("t1", WEB_SEARCH, {"query": "Ash Placeholder"}),
                tool_turn("t2", FETCH_PAGE, {"url": PROFILE_URL}),
                tool_turn(
                    "t3",
                    SUBMIT,
                    {
                        "email": "Ash.Placeholder@Uni.example.edu",
                        "source_url": PROFILE_URL,
                        "linkedin_url": "https://uk.linkedin.com/in/Ash-Placeholder-1a2b3c/",
                    },
                ),
            ]
        )

        # Act
        result = service.find(QUERY, user=self.user)

        # Assert: stored in one form, with the page that linked to it.
        self.assertEqual(result.status, FOUND)
        self.assertEqual(
            (result.linkedin_url, result.linkedin_source_url), (LINKEDIN, PROFILE_URL)
        )
        self.assertEqual(self._tool_results()[1]["linkedin_profiles"], [LINKEDIN])

    def test_keeps_a_linkedin_search_result_that_names_the_person(self):
        # Arrange
        self.search.results = [
            {
                "title": "Ásh Placeholder - Senior Scientist | LinkedIn",
                "url": LINKEDIN,
                "description": "University Placeholder. Chemistry.",
            }
        ]
        service = self._service(
            [
                tool_turn("t1", WEB_SEARCH, {"query": "Ash Placeholder linkedin"}),
                tool_turn("t2", SUBMIT, {"email": None, "linkedin_url": LINKEDIN}),
            ]
        )

        # Act
        result = service.find(QUERY, user=self.user)

        # Assert: no address, but the profile, with no source page.
        self.assertEqual(
            (result.status, result.linkedin_url, result.linkedin_source_url),
            (NOT_FOUND, LINKEDIN, ""),
        )

    def test_refuses_a_linkedin_profile_nothing_ties_to_the_person(self):
        # Arrange: a result for someone else, and a URL the lookup never saw.
        self.search.results = [
            *SEARCH_RESULTS,
            {"title": "Kim Other | LinkedIn", "url": OTHER_LINKEDIN, "description": ""},
        ]
        service = self._service(
            [
                tool_turn("t1", WEB_SEARCH, {"query": "Ash Placeholder"}),
                tool_turn(
                    "t2",
                    SUBMIT,
                    {
                        "email": "ash@lab.example.org",
                        "source_url": SNIPPET_URL,
                        "linkedin_url": OTHER_LINKEDIN,
                    },
                ),
                tool_turn(
                    "t3",
                    SUBMIT,
                    {
                        "email": "ash@lab.example.org",
                        "source_url": SNIPPET_URL,
                        "linkedin_url": LINKEDIN,
                    },
                ),
                tool_turn(
                    "t4",
                    SUBMIT,
                    {"email": "ash@lab.example.org", "source_url": SNIPPET_URL},
                ),
            ]
        )

        # Act
        result = service.find(QUERY, user=self.user)

        # Assert: both refused; the address alone is then recorded.
        refusals = self._tool_results()[1:3]
        self.assertTrue(all("LinkedIn URL" in r["error"] for r in refusals))
        self.assertEqual((result.status, result.linkedin_url), (FOUND, ""))

    def test_never_reads_linkedin_and_spends_no_page_read_on_it(self):
        # Arrange
        self.search.results = [
            {"title": "Ash Placeholder | LinkedIn", "url": LINKEDIN, "description": ""}
        ]
        service = self._service(
            [
                tool_turn("t1", WEB_SEARCH, {"query": "Ash Placeholder"}),
                *[tool_turn(f"f{i}", FETCH_PAGE, {"url": LINKEDIN}) for i in range(5)],
                tool_turn("t2", FETCH_PAGE, {"url": PAPER_URL}),
                tool_turn("t3", SUBMIT, {}),
            ]
        )

        # Act
        service.find(QUERY, user=self.user)

        # Assert
        self.assertEqual(self.reader.read_urls, [PAPER_URL])
        self.assertIn("does not read pages on", self._tool_results()[1]["error"])

    def test_an_address_from_a_denied_site_is_refused(self):
        # Arrange
        self.search.results = [
            {
                "title": "Ash Placeholder | ResearchGate",
                "url": "https://www.researchgate.net/profile/Ash-Placeholder",
                "description": "Contact ash@uni.example.edu",
            }
        ]
        service = self._service(
            [
                tool_turn("t1", WEB_SEARCH, {"query": "Ash Placeholder"}),
                tool_turn(
                    "t2",
                    SUBMIT,
                    {
                        "email": "ash@uni.example.edu",
                        "source_url": "https://www.researchgate.net/profile/Ash-Placeholder",
                    },
                ),
                text_turn("Done."),
            ]
        )

        # Act
        result = service.find(QUERY, user=self.user)

        # Assert
        self.assertEqual(result.status, NOT_FOUND)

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


class LinkedInHelperTests(PlainTestCase):
    def test_linkedin_profile_keeps_one_form_of_a_profile_url(self):
        for url in (
            "https://www.linkedin.com/in/Ash-Placeholder-1a2b3c",
            "http://linkedin.com/in/ash-placeholder-1a2b3c/",
            "https://de.linkedin.com/in/ash-placeholder-1a2b3c/en",
            "https://www.linkedin.com/in/ash-placeholder-1a2b3c?trk=x#y",
        ):
            with self.subTest(url=url):
                self.assertEqual(linkedin_profile(url), LINKEDIN)

    def test_linkedin_profile_refuses_what_is_not_a_profile(self):
        for url in (
            "https://www.linkedin.com/company/placeholder",
            "https://www.linkedin.com/in/ash-placeholder/details/experience",
            "https://www.linkedin.com.evil.example/in/ash-placeholder",
            "https://notlinkedin.com/in/ash-placeholder",
            "ftp://www.linkedin.com/in/ash-placeholder",
            "https://www.linkedin.com/in/a",
            "",
            None,
        ):
            with self.subTest(url=url):
                self.assertIsNone(linkedin_profile(url))

    def test_names_person_needs_two_names_as_whole_words(self):
        self.assertTrue(names_person("Ash Q. Placeholder", "ÁSH PLACEHOLDER - Pfizer"))
        self.assertFalse(names_person("Ash Q. Placeholder", "Ash Other - Pfizer"))
        self.assertFalse(names_person("Ash Placeholder", "Ashley Placeholders"))
        self.assertTrue(names_person("Placeholder", "Dr Placeholder"))
        self.assertFalse(names_person("", "anything"))

    def test_denied_covers_login_walled_sites_and_their_subdomains(self):
        for url in (
            LINKEDIN,
            "https://uk.linkedin.com/in/x",
            "https://www.researchgate.net/profile/x",
            "https://scholar.google.co.uk/citations?user=x",
            "https://x.com/someone",
        ):
            with self.subTest(url=url):
                self.assertTrue(denied(url))
        self.assertFalse(denied(PROFILE_URL))
        self.assertFalse(denied("https://notlinkedin.com/in/x"))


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

    def test_adds_linkedin_profile_links_from_anywhere_on_the_page(self):
        # Arrange
        body = (
            b"<html><body><main><p>Ash Placeholder</p></main><footer><a "
            b'href="https://www.linkedin.com/in/ash-placeholder-1a2b3c/">in</a>'
            b"</footer></body></html>"
        )

        def handler(request):
            headers = {"content-type": "text/html"}
            return httpx.Response(200, headers=headers, content=body)

        # Act
        page = self._reader(handler).read(PROFILE_URL)

        # Assert
        self.assertIn(f"LinkedIn links on the page: {LINKEDIN}", page.text)

    def test_never_requests_a_denied_site_nor_asks_exa_for_it(self):
        # Arrange
        fallback = Mock(configured=True)
        handler = Mock()

        # Act / Assert
        with self.assertRaises(PageDeniedError):
            self._reader(handler, fallback).read(LINKEDIN)
        handler.assert_not_called()
        fallback.text.assert_not_called()

    def test_refuses_a_redirect_to_a_denied_site_without_a_fallback(self):
        # Arrange
        fallback = Mock(configured=True)

        def handler(request):
            return httpx.Response(302, headers={"location": LINKEDIN})

        # Act / Assert
        with self.assertRaises(PageDeniedError):
            self._reader(handler, fallback).read(PROFILE_URL)
        fallback.text.assert_not_called()
