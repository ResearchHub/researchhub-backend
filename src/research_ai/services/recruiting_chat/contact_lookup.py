"""Finding a listed researcher's public professional email address and
LinkedIn profile.

OpenAlex has no email addresses. A lookup runs a short agent with three
tools: ``web_search`` (Brave), ``fetch_page`` (the page's text, read directly
or through Exa) and ``submit``. The model decides where to look and which
address belongs to the person; the rule on what counts is the service's:

- An address counts only if it appears, as written, in the text of a page
  this lookup fetched from the URL submitted as its source, or in a search
  result's text for that URL. ``submit`` refuses anything else, and the
  result is checked again before it is returned (``_LookupRun.result``). An
  address is never built from a name and a domain pattern; the stored address
  is the form found on the page.
- Pages are fetched only from URLs this lookup has seen: the person's paper
  and ORCID links, search results, and links on pages already fetched.

The lookup also keeps a LinkedIn profile URL, without ever reading LinkedIn:
pages on ``DENIED_HOSTS`` (LinkedIn, other sites behind a login, and contact
data brokers) are never fetched, directly or through Exa, and are not accepted
as an address's source. A profile URL counts only if a page this lookup read
links to it, or a search result for it names the person (``names_person``);
the first is stored with that page as its source, the second with none.

Each lookup is bounded: ``ContactLookupConfig`` caps searches, fetches, model
turns, output tokens and wall time. Model spend is checked against and
recorded to the user's daily AI budget under
``RECRUITING_CONTACT_LOOKUP_FEATURE`` (``AgentLoopBudgetRecorder``); a spent
budget raises ``ContactLookupRefusedError``. Every other failure (provider error,
timeout, iteration limit) is an ordinary "not found".
"""

import html
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import unquote, urldefrag, urljoin, urlsplit

import httpx

from research_ai.prompts.recruiting_chat_prompts import (
    build_contact_lookup_system_prompt,
    build_contact_lookup_user_prompt,
)
from research_ai.services.agent import (
    AgentService,
    BudgetExceededError,
    LLMProvider,
    Tool,
    Toolset,
    resolve_provider,
    split_model_ref,
)
from research_ai.services.agent.model_capabilities import model_capabilities
from research_ai.services.recruiting_chat.linkedin import (
    LINKEDIN_LINK,
    linkedin_profile,
    names_person,
)
from research_ai.services.usage_budget import (
    AgentLoopBudgetRecorder,
    UsageLimitExceededError,
    check_spend_admission,
    resolve_ai_tier,
    resolve_default_model,
)
from research_ai.services.usage_budget.config import (
    RECRUITING_CONTACT_LOOKUP_FEATURE,
)
from research_ai.services.web_fetch.exa import ExaContents, FallbackError
from research_ai.services.web_fetch.html_text import (
    html_to_markdown,
    looks_like_challenge,
)
from research_ai.services.web_fetch.scope import UrlNotAllowedError, clean_url
from utils.brave_search import BraveSearch
from utils.safe_http import UnsafeAddressError, public_http_client

logger = logging.getLogger(__name__)

FOUND = "found"
NOT_FOUND = "not_found"

WEB_SEARCH = "web_search"
FETCH_PAGE = "fetch_page"
SUBMIT = "submit"

USER_AGENT = (
    "ResearchHubBot/1.0 (+https://www.researchhub.com; looks up a researcher's "
    "public contact page for a recruiter)"
)
_ACCEPT = "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.1"
_HTML_TYPES = frozenset({"text/html", "application/xhtml+xml"})
_TEXT_TYPES = frozenset({"text/plain"})
_MAX_REDIRECTS = 5
# The most mailto or LinkedIn links from a page's raw HTML added to its text.
_MAX_RAW_LINKS = 20
# The stored source's column width.
_MAX_SOURCE_URL_CHARS = 2048

_EMAIL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._%+-]*@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,24}")
# What an image or asset name looks like when it matches the address pattern.
_ASSET_SUFFIX = re.compile(r"\.(?:png|jpe?g|gif|svg|webp|css|js)$", re.IGNORECASE)
_MAILTO = re.compile(r"mailto:([^\"'<>\s?]+)", re.IGNORECASE)
_URL = re.compile(r"https?://[^\s<>\"'()\[\]]+")
_TAG = re.compile(r"<[^>]+>")

# Never fetched, and never an address's source: sites behind a login or whose
# terms forbid automated reading, and brokers of personal contact data.
DENIED_HOSTS = frozenset(
    {
        "linkedin.com",
        "lnkd.in",
        "researchgate.net",
        "academia.edu",
        "facebook.com",
        "instagram.com",
        "x.com",
        "twitter.com",
        "tiktok.com",
        "apollo.io",
        "contactout.com",
        "lusha.com",
        "rocketreach.co",
        "signalhire.com",
        "zoominfo.com",
    }
)


def denied(url) -> bool:
    """Whether ``url`` is on a host this lookup never reads (``DENIED_HOSTS``,
    or Google Scholar)."""
    try:
        host = (urlsplit(str(url or "").strip()).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if host.startswith("scholar.google."):
        return True
    return any(host == d or host.endswith(f".{d}") for d in DENIED_HOSTS)


@dataclass(frozen=True)
class ContactQuery:
    """The person to look up, as the list holds them."""

    openalex_id: str
    name: str
    institution: str = ""
    orcid: str = ""
    # ``{"title", "url", "year", "corresponding"}``, strongest first.
    papers: tuple[dict, ...] = ()


@dataclass(frozen=True)
class ContactResult:
    """A lookup's outcome: ``found`` with the address and its page, or not.

    ``status`` is about the address. A LinkedIn profile may come with either:
    ``linkedin_source_url`` is the page that linked to it, or blank when it
    came from a search result naming the person.
    """

    status: str
    email: str = ""
    source_url: str = ""
    linkedin_url: str = ""
    linkedin_source_url: str = ""


class ContactLookupRefusedError(Exception):
    """The user's daily AI budget is spent; no lookup was (or will be) run."""


@dataclass(frozen=True)
class ContactLookupConfig:
    # One search more than an address needs, for a LinkedIn profile.
    max_searches: int = 4
    max_fetches: int = 4
    max_iterations: int = 9
    max_tokens: int = 1024
    # Tools stop working after this; the model gets ``grace_seconds`` more to
    # submit, after which no further model call is made.
    timeout_seconds: float = 90.0
    grace_seconds: float = 20.0
    fetch_timeout_seconds: float = 15.0
    max_page_bytes: int = 3 * 1024 * 1024
    max_page_chars: int = 100_000
    search_results: int = 5
    excerpt_chars: int = 1_500
    context_chars: int = 120
    max_emails_shown: int = 10
    max_links_shown: int = 15
    max_papers: int = 5


def _canonical(url: str) -> str:
    return urldefrag(url).url.rstrip("/")


def email_on_page(email: str, text: str) -> str | None:
    """``email`` as written in ``text``, or ``None`` if it does not appear there.

    Case-insensitive, and only as a whole address: not inside a longer local
    part (``xjane@``) or a longer domain (``uni.edu`` in ``uni.edu.au``).
    """
    email = (email or "").strip()
    if not _EMAIL.fullmatch(email):
        return None
    match = re.search(
        rf"(?<![A-Za-z0-9._%+-]){re.escape(email)}(?![A-Za-z0-9-]|\.[A-Za-z0-9])",
        text or "",
        re.IGNORECASE,
    )
    return match.group(0) if match else None


def emails_in(text: str) -> list[str]:
    """The distinct addresses written in ``text``, in order."""
    found = {}
    for match in _EMAIL.finditer(text or ""):
        address = match.group(0).rstrip(".")
        if _ASSET_SUFFIX.search(address):
            continue
        found.setdefault(address.lower(), address)
    return list(found.values())


@dataclass(frozen=True)
class Page:
    url: str
    title: str
    text: str


class PageUnavailableError(Exception):
    """The page could not be read; the message is safe to show the model."""


class PageDeniedError(PageUnavailableError):
    """The page is on a host this lookup never reads; no fallback is tried."""


def _denied_message(url: str) -> str:
    host = urlsplit(url).hostname or url
    return (
        f"This lookup does not read pages on {host}. A LinkedIn profile seen in "
        "a search result or linked from a page can still be submitted as "
        "linkedin_url."
    )


class PageReader:
    """The text of a public web page: requested directly, else through Exa.

    A direct request reaches public addresses only (``public_http_client``),
    follows at most ``_MAX_REDIRECTS`` redirects, and reads HTML or plain text
    up to ``max_bytes``. Addresses in ``mailto:`` links anywhere on an HTML
    page are appended to its text, since the readable text drops navigation
    and footers, as are LinkedIn profile links. Anything else, or a failed
    request, goes to Exa when it is configured. A URL on a denied host
    (``denied``), or one that redirects to one, raises ``PageDeniedError``.
    """

    def __init__(
        self,
        *,
        http: httpx.Client | None = None,
        fallback: ExaContents | None = None,
        timeout_seconds: float = 15.0,
        max_bytes: int = 3 * 1024 * 1024,
        max_chars: int = 100_000,
    ):
        self._http = http
        self.fallback = ExaContents() if fallback is None else fallback
        self._timeout = timeout_seconds
        self._max_bytes = max_bytes
        self._max_chars = max_chars

    @property
    def http(self) -> httpx.Client:
        if self._http is None:
            self._http = public_http_client(
                timeout=httpx.Timeout(self._timeout, connect=5.0),
                headers={"User-Agent": USER_AGENT, "Accept": _ACCEPT},
            )
        return self._http

    def read(self, url: str) -> Page:
        try:
            url = clean_url(url)
        except UrlNotAllowedError as exc:
            raise PageUnavailableError(str(exc))
        if denied(url):
            raise PageDeniedError(_denied_message(url))
        try:
            return self._direct(url)
        except PageDeniedError:
            raise
        except UnsafeAddressError:
            raise PageUnavailableError(f"{url} is not on the public internet")
        except PageUnavailableError as exc:
            reason = str(exc)
        if not self.fallback.configured:
            raise PageUnavailableError(f"Could not read {url}: {reason}")
        try:
            title, text = self.fallback.text(
                url, max_chars=self._max_chars, timeout=self._timeout
            )
        except FallbackError as exc:
            raise PageUnavailableError(f"Could not read {url}: {reason}; {exc}")
        return Page(url=url, title=title, text=text.replace("\x00", ""))

    def _direct(self, url: str) -> Page:
        deadline = time.monotonic() + self._timeout
        current = url
        for _ in range(_MAX_REDIRECTS + 1):
            try:
                with self.http.stream("GET", current) as response:
                    if not response.is_redirect:
                        return self._page(response, url, current, deadline)
                    location = response.headers.get("location")
            except httpx.HTTPError as exc:
                raise PageUnavailableError(f"request failed ({type(exc).__name__})")
            if not location:
                raise PageUnavailableError("redirect without a location")
            try:
                current = clean_url(urljoin(current, location))
            except ValueError:  # UrlNotAllowedError, or a malformed location
                raise PageUnavailableError("redirected to a URL that cannot be read")
            if denied(current):
                raise PageDeniedError(_denied_message(current))
        raise PageUnavailableError("too many redirects")

    def _page(self, response, url: str, final_url: str, deadline: float) -> Page:
        if not 200 <= response.status_code < 300:
            raise PageUnavailableError(f"HTTP {response.status_code}")
        content_type = (
            response.headers.get("content-type", "").split(";")[0].strip().lower()
        )
        if content_type not in _HTML_TYPES | _TEXT_TYPES:
            raise PageUnavailableError(
                f"unsupported content type {content_type or 'none'}"
            )
        body = bytearray()
        for chunk in response.iter_bytes():
            body += chunk
            if len(body) > self._max_bytes:
                raise PageUnavailableError("too large")
            if time.monotonic() > deadline:
                raise PageUnavailableError("timed out")
        data = bytes(body)
        encoding = response.charset_encoding
        if content_type in _TEXT_TYPES:
            text = data.decode(encoding or "utf-8", "replace")
            return Page(url=url, title="", text=text[: self._max_chars])
        if looks_like_challenge(data):
            raise PageUnavailableError("bot challenge page")
        title, text = html_to_markdown(data, base_url=final_url, encoding=encoding)
        # Cut before the links found in the raw page are added, so they stay.
        text = text.replace("\x00", "")[: self._max_chars]
        raw = data.decode(encoding or "utf-8", "replace")
        linked = [
            address
            for address in (unquote(value) for value in _MAILTO.findall(raw))
            if _EMAIL.fullmatch(address)
        ]
        if linked:
            addresses = list(dict.fromkeys(linked))[:_MAX_RAW_LINKS]
            text = f"{text}\n\nEmail links on the page: {', '.join(addresses)}"
        profiles = [
            profile
            for profile in map(linkedin_profile, LINKEDIN_LINK.findall(raw))
            if profile
        ]
        if profiles:
            profiles = list(dict.fromkeys(profiles))[:_MAX_RAW_LINKS]
            text = f"{text}\n\nLinkedIn links on the page: {', '.join(profiles)}"
        return Page(url=url, title=title, text=text.replace("\x00", ""))


class _Deadline:
    """An inner loop recorder that refuses model calls past the hard deadline."""

    def __init__(self, deadline: float, clock: Callable[[], float]):
        self._ends_at = deadline
        self._clock = clock

    def before_model_call(self) -> None:
        if self._clock() > self._ends_at:
            raise TimeoutError("contact lookup ran out of time")

    def record_message(self, message, *, turn=None) -> None:
        # This recorder only enforces the deadline; it keeps no messages.
        pass


@dataclass
class _LookupRun:
    """One lookup's tools and what they saw, which the submission is checked against."""

    query: ContactQuery
    search: BraveSearch
    reader: PageReader
    config: ContactLookupConfig
    clock: Callable[[], float]
    soft_deadline: float
    # Canonical URL -> text this lookup read for it (pages and search results).
    evidence: dict[str, list[str]] = field(default_factory=dict)
    known_urls: set[str] = field(default_factory=set)
    # LinkedIn profile -> the first page read that links to it.
    linkedin_links: dict[str, str] = field(default_factory=dict)
    # LinkedIn profile -> the titles and snippets of search results for it.
    linkedin_results: dict[str, list[str]] = field(default_factory=dict)
    searches: int = 0
    fetches: int = 0
    submitted: tuple[str, str] | None = None
    submitted_linkedin: str | None = None

    def __post_init__(self):
        for paper in self.query.papers:
            self._know(paper.get("url"))
        if self.query.orcid:
            self._know(f"https://orcid.org/{self.query.orcid}")

    def _know(self, url) -> None:
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            self.known_urls.add(_canonical(url))

    def _record(self, url: str, text: str) -> None:
        self.evidence.setdefault(_canonical(url), []).append(text)

    def _out_of_time(self) -> bool:
        return self.clock() > self.soft_deadline

    def tools(self) -> list[Tool]:
        config = self.config
        return [
            Tool(
                name=WEB_SEARCH,
                description=(
                    "Search the web. Returns each result's title, URL and "
                    f"snippet. At most {config.max_searches} searches."
                ),
                input_schema={
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
                handler=self._web_search,
            ),
            Tool(
                name=FETCH_PAGE,
                description=(
                    "Read a page: a search result, one of the person's paper "
                    "or ORCID links, or a link on a page already read. Returns "
                    "the title, every email address on the page with the text "
                    "around it, the LinkedIn profiles it links to, an excerpt, "
                    f"and links. At most {config.max_fetches} pages. LinkedIn "
                    "and other sites behind a login are never read."
                ),
                input_schema={
                    "type": "object",
                    "properties": {"url": {"type": "string"}},
                    "required": ["url"],
                },
                handler=self._fetch_page,
            ),
            Tool(
                name=SUBMIT,
                description=(
                    "Finish. Give the person's address exactly as written on "
                    "a page you read or a search result, with that page's URL "
                    "as source_url; or give no email when none was found. An "
                    "address not written at source_url is refused. Give "
                    "linkedin_url only for this person's profile, linked from a "
                    "page you read or a search result whose title or snippet "
                    "names them; anything else is refused."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "email": {"type": ["string", "null"]},
                        "source_url": {"type": ["string", "null"]},
                        "linkedin_url": {"type": ["string", "null"]},
                    },
                },
                handler=self._submit,
                is_terminal=True,
            ),
        ]

    def _web_search(self, args: dict) -> dict:
        query = " ".join(str((args or {}).get("query") or "").split())
        if not query:
            return {"error": "query is required"}
        if self._out_of_time():
            return {"error": "Time is up. Call submit now."}
        if self.searches >= self.config.max_searches:
            return {"error": "No searches left. Read a page or call submit."}
        self.searches += 1
        try:
            results = self.search.search(query, count=self.config.search_results)
        except Exception:  # noqa: BLE001  # handlers report, never raise
            logger.warning("contact lookup search failed", exc_info=True)
            return {"error": "The search failed."}
        shown = []
        for item in results or []:
            url = str(item.get("url") or "")
            if not url:
                continue
            title = html.unescape(_TAG.sub("", str(item.get("title") or "")))
            snippet = html.unescape(_TAG.sub("", str(item.get("description") or "")))
            self._know(url)
            self._record(url, f"{title}\n{snippet}")
            profile = linkedin_profile(url)
            if profile:
                self.linkedin_results.setdefault(profile, []).append(
                    f"{title}\n{snippet}"
                )
            shown.append({"title": title, "url": url, "snippet": snippet})
        return {"query": query, "results": shown}

    def _fetch_page(self, args: dict) -> dict:
        url = str((args or {}).get("url") or "").strip()
        if not url:
            return {"error": "url is required"}
        if self._out_of_time():
            return {"error": "Time is up. Call submit now."}
        if _canonical(url) not in self.known_urls:
            return {
                "error": (
                    "Only a search result, the person's paper or ORCID links, "
                    "or a link on a page already read can be fetched."
                )
            }
        if denied(url):
            return {"error": _denied_message(url)}
        if self.fetches >= self.config.max_fetches:
            return {"error": "No page reads left. Call submit."}
        self.fetches += 1
        try:
            page = self.reader.read(url)
        except PageUnavailableError as exc:
            return {"error": str(exc)}
        except Exception:  # noqa: BLE001  # handlers report, never raise
            logger.warning("contact lookup fetch failed", exc_info=True)
            return {"error": "The page could not be read."}
        self._record(url, page.text)
        links, profiles = self._page_links(url, page.text)
        return {
            "url": url,
            "title": page.title,
            "emails": [
                {"email": address, "context": self._context(page.text, address)}
                for address in emails_in(page.text)[: self.config.max_emails_shown]
            ],
            "linkedin_profiles": profiles[: self.config.max_links_shown],
            "excerpt": page.text[: self.config.excerpt_chars],
            "links": links[: self.config.max_links_shown],
        }

    def _page_links(self, url: str, text: str) -> tuple[list[str], list[str]]:
        """The new links and the LinkedIn profiles on the page at ``url``.

        Links become fetchable; profiles are noted as linked from ``url``.
        """
        links = []
        profiles = {}
        for link in _URL.findall(text):
            link = link.rstrip(".,;:")
            profile = linkedin_profile(link)
            if profile:
                profiles[profile] = None
                self.linkedin_links.setdefault(profile, url)
            elif _canonical(link) not in self.known_urls:
                self._know(link)
                links.append(link)
        return links, list(profiles)

    def _context(self, text: str, address: str) -> str:
        index = text.lower().find(address.lower())
        width = self.config.context_chars
        start, end = max(0, index - width), index + len(address) + width
        return " ".join(text[start:end].split())

    def verified(self, email, source_url) -> str | None:
        """``email`` as written at ``source_url`` by this lookup, else ``None``."""
        if not isinstance(email, str) or not isinstance(source_url, str):
            return None
        if len(source_url) > _MAX_SOURCE_URL_CHARS or denied(source_url):
            return None
        for text in self.evidence.get(_canonical(source_url), ()):
            written = email_on_page(email, text)
            if written:
                return written
        return None

    def linkedin_source(self, url) -> tuple[str, str] | None:
        """``url``'s profile and the page that linked to it (``""`` for a
        search result naming the person), or ``None`` if neither saw it."""
        if not isinstance(url, str):
            return None
        profile = linkedin_profile(url)
        if profile is None:
            return None
        if profile in self.linkedin_links:
            return profile, self.linkedin_links[profile]
        if any(
            names_person(self.query.name, text)
            for text in self.linkedin_results.get(profile, ())
        ):
            return profile, ""
        return None

    def _submit(self, args: dict) -> dict:
        args = args or {}
        email = args.get("email")
        source_url = args.get("source_url")
        linkedin_url = args.get("linkedin_url")
        errors = []
        if email and not self.verified(email, source_url):
            errors.append(
                "That address is not written in what this lookup read from "
                "source_url. Submit an address exactly as it appears on a "
                "page you read or a search result, with that URL, or "
                "submit with no email."
            )
        if linkedin_url and self.linkedin_source(linkedin_url) is None:
            errors.append(
                "That LinkedIn URL is neither a profile linked from a page you "
                "read nor a search result whose title or snippet names this "
                "person. Submit one that is, or no linkedin_url."
            )
        if errors:
            return {"error": " ".join(errors)}
        self.submitted = (email, source_url) if email else None
        self.submitted_linkedin = linkedin_url or None
        recorded = {"recorded": "found" if email else "not found"}
        if linkedin_url:
            recorded["linkedin"] = "recorded"
        return recorded

    def result(self) -> ContactResult:
        linkedin = (
            self.linkedin_source(self.submitted_linkedin)
            if self.submitted_linkedin
            else None
        )
        linkedin_url, linkedin_source_url = linkedin or ("", "")
        written = self.verified(*self.submitted) if self.submitted else None
        if not written:
            return ContactResult(
                NOT_FOUND,
                linkedin_url=linkedin_url,
                linkedin_source_url=linkedin_source_url,
            )
        return ContactResult(
            FOUND,
            email=written,
            source_url=self.submitted[1],
            linkedin_url=linkedin_url,
            linkedin_source_url=linkedin_source_url,
        )


def _default_provider(model_ref: str) -> LLMProvider:
    provider_name, model_id = split_model_ref(model_ref)
    effort = None
    if model_id and "low" in model_capabilities(provider_name, model_id).effort:
        effort = "low"
    return resolve_provider(model_ref, effort=effort)


class ContactLookupService:
    """Look up one person's public professional email address and LinkedIn
    profile.

    Every collaborator is injectable: ``search`` (Brave), ``reader`` (pages),
    ``provider_factory`` (model ref -> provider), ``model_ref`` (by default
    the user's tier default model), ``config``, and ``clock`` (monotonic
    seconds). Safe to call from several threads at once.
    """

    def __init__(
        self,
        *,
        search: BraveSearch | None = None,
        reader: PageReader | None = None,
        provider_factory: Callable[[str], LLMProvider] | None = None,
        model_ref: str | None = None,
        config: ContactLookupConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.config = config or ContactLookupConfig()
        self.search = BraveSearch() if search is None else search
        self.reader = (
            PageReader(
                timeout_seconds=self.config.fetch_timeout_seconds,
                max_bytes=self.config.max_page_bytes,
                max_chars=self.config.max_page_chars,
            )
            if reader is None
            else reader
        )
        self._provider_factory = provider_factory or _default_provider
        self._model_ref = model_ref
        self._clock = clock

    def find(self, query: ContactQuery, *, user) -> ContactResult:
        """``query``'s address, or not found; raises ``ContactLookupRefusedError``."""
        try:
            check_spend_admission(user)
        except UsageLimitExceededError as exc:
            raise ContactLookupRefusedError(str(exc)) from exc
        if not self.search.configured:
            logger.warning("contact lookup skipped: web search is not configured")
            return ContactResult(NOT_FOUND)
        started = self._clock()
        config = self.config
        run = _LookupRun(
            query=query,
            search=self.search,
            reader=self.reader,
            config=config,
            clock=self._clock,
            soft_deadline=started + config.timeout_seconds,
        )
        try:
            model_ref = self._model_ref or resolve_default_model(resolve_ai_tier(user))
            provider = self._provider_factory(model_ref)
            provider_name, model_id = split_model_ref(model_ref)
            recorder = AgentLoopBudgetRecorder(
                user=user,
                feature=RECRUITING_CONTACT_LOOKUP_FEATURE,
                provider=provider_name,
                model_id=getattr(provider, "model_id", None) or model_id or "",
                recorder=_Deadline(
                    started + config.timeout_seconds + config.grace_seconds,
                    self._clock,
                ),
            )
            agent = AgentService(
                provider=provider, max_iterations=config.max_iterations
            ).create_agent(
                Toolset(run.tools()),
                system_prompt=build_contact_lookup_system_prompt(),
                max_tokens=config.max_tokens,
                recorder=recorder,
            )
            agent.run(build_contact_lookup_user_prompt(query, config.max_papers))
        except BudgetExceededError as exc:
            raise ContactLookupRefusedError(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001  # any failure is "not found"
            logger.warning(
                "contact lookup for %s ended without a result: %s",
                query.openalex_id,
                exc,
            )
        result = run.result()
        logger.info(
            "contact lookup %s: %s (searches=%d, fetches=%d, ms=%d)",
            query.openalex_id,
            result.status,
            run.searches,
            run.fetches,
            (self._clock() - started) * 1000,
        )
        return result
