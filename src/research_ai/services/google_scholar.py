"""A researcher's public Google Scholar profile, read for a chat agent.

Google Scholar has no API, so the profile page is requested and parsed. Its
article list sits inside a ``<form>``, which the generic page-to-Markdown
conversion of ``web_fetch`` drops, so the page is parsed here instead. When
Google refuses the request (Scholar rate-limits cloud addresses), the page's
text is asked of the fetch API instead, unparsed.
"""

import logging
import re
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from research_ai.services.web_fetch.exa import ExaContents, FallbackError

logger = logging.getLogger(__name__)

PROFILE_URL = "https://scholar.google.com/citations"
SORT_CITED = "cited"
SORT_RECENT = "recent"
# The most articles one profile page lists.
MAX_ARTICLES = 100
_MAX_CO_AUTHORS = 20
_MAX_FALLBACK_CHARS = 30_000
_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
_HEADERS = {
    "User-Agent": (
        "ResearchHubBot/1.0 (+https://www.researchhub.com; reads the Google "
        "Scholar profile a user linked from their ResearchHub profile)"
    ),
    "Accept": "text/html",
    "Accept-Language": "en",
}
_USER_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


class ScholarUnavailableError(Exception):
    """The profile could not be read; the message is written for the model."""


def scholar_user_id(url) -> str | None:
    """The ``user`` id of a Google Scholar profile URL, or None if it is not one."""
    parts = urlsplit(str(url or "").strip())
    host = (parts.hostname or "").lower()
    if not host.startswith("scholar.google."):
        return None
    if "/citations" not in parts.path.lower():
        return None
    user = (parse_qs(parts.query).get("user") or [None])[0]
    return user if user and _USER_ID.fullmatch(user) else None


def profile_url(user_id: str) -> str:
    return f"{PROFILE_URL}?user={user_id}"


class GoogleScholarClient:
    """``profile(user_id)``: the parsed page, or the fetch API's text of it.

    ``http`` and ``fallback`` are injectable for tests.
    """

    def __init__(
        self, *, http: httpx.Client | None = None, fallback: ExaContents | None = None
    ):
        self._http = http
        self.fallback = ExaContents() if fallback is None else fallback

    @property
    def http(self) -> httpx.Client:
        if self._http is None:
            self._http = httpx.Client(
                timeout=_TIMEOUT, headers=_HEADERS, follow_redirects=False
            )
        return self._http

    def profile(self, user_id: str, *, sort: str = SORT_CITED) -> dict:
        """The profile with up to ``MAX_ARTICLES`` articles in ``sort`` order.

        Raises ``ScholarUnavailableError``.
        """
        if not _USER_ID.fullmatch(user_id or ""):
            raise ScholarUnavailableError("not a Google Scholar profile id")
        # Scholar's robots.txt allows /citations?user= but disallows any URL
        # with cstart=, so the page is sized, never offset.
        params = {"user": user_id, "hl": "en", "pagesize": MAX_ARTICLES}
        if sort == SORT_RECENT:
            params["sortby"] = "pubdate"
        url = str(httpx.URL(PROFILE_URL, params=params))
        try:
            response = self.http.get(url)
        except httpx.HTTPError as exc:
            reason = f"request failed ({type(exc).__name__})"
        else:
            reason = _refusal(response)
            if reason is None:
                return {"source": "google_scholar", **parse_profile(response.text)}
        logger.info("google_scholar direct read failed: %s", reason)
        return self._fallback(url, reason)

    def _fallback(self, url: str, reason: str) -> dict:
        failed = f"Google Scholar did not serve the profile ({reason})"
        if not self.fallback.configured:
            raise ScholarUnavailableError(f"{failed}.")
        try:
            title, text = self.fallback.text(
                url, max_chars=_MAX_FALLBACK_CHARS, timeout=30.0
            )
        except FallbackError as exc:
            raise ScholarUnavailableError(f"{failed}; {exc}.")
        if not text.strip():
            raise ScholarUnavailableError(f"{failed}; the fetch service had no text.")
        return {
            "source": "fetch_service_text",
            "note": (
                "Google Scholar refused a direct read, so this is the page's "
                "text as a fetch service saw it: unparsed and possibly stale."
            ),
            "title": title,
            "text": text,
        }


def _refusal(response: httpx.Response) -> str | None:
    """Why ``response`` is not the profile page, or None when it is."""
    if response.is_redirect:
        # Rate-limited clients are sent to a CAPTCHA at google.com/sorry.
        return "redirected, likely to a CAPTCHA"
    if response.status_code != 200:
        return f"HTTP {response.status_code}"
    if 'id="gsc_prf_in"' not in response.text:
        return "the page has no profile on it"
    return None


def parse_profile(html: str) -> dict:
    """The name, affiliation, metrics, articles and co-authors on a profile page."""
    soup = BeautifulSoup(html, "lxml")
    name = soup.select_one("#gsc_prf_in")
    affiliation = soup.select_one("#gsc_prf_i .gsc_prf_il:not([id])")
    homepages = [link["href"] for link in soup.select("#gsc_prf_ivh a[href]")]
    return {
        "name": _text(name),
        "affiliation": _text(affiliation),
        "interests": [_text(a) for a in soup.select("#gsc_prf_int a") if _text(a)],
        "homepage": homepages[0] if homepages else None,
        "metrics": _metrics(soup),
        "articles": [_article(row) for row in soup.select("tr.gsc_a_tr")][
            :MAX_ARTICLES
        ],
        "co_authors": _co_authors(soup),
    }


def _metrics(soup) -> dict:
    """``{"citations": {"all": n, "since_2021": n}, "h_index": ...}``."""
    headers = [_text(th) for th in soup.select("#gsc_rsb_st thead th")][1:]
    keys = [
        "all" if header == "All" else re.sub(r"\W+", "_", header.lower()).strip("_")
        for header in headers
    ]
    metrics = {}
    for row in soup.select("#gsc_rsb_st tbody tr"):
        label = row.select_one(".gsc_rsb_sc1")
        values = [_int(td) for td in row.select(".gsc_rsb_std")]
        if label is None or not _text(label):
            continue
        metric = re.sub(r"\W+", "_", _text(label).lower()).strip("_")
        metrics[metric] = dict(zip(keys, values))
    return metrics


def _article(row) -> dict:
    title = row.select_one("a.gsc_a_at")
    details = row.select(".gsc_a_t .gs_gray")
    venue = details[1] if len(details) > 1 else None
    if venue is not None:
        for year_suffix in venue.select(".gs_oph"):
            year_suffix.decompose()
    return {
        "title": _text(title),
        "authors": _text(details[0]) if details else None,
        "venue": _text(venue),
        "year": _int(row.select_one(".gsc_a_y .gsc_a_h")),
        "cited_by": _int(row.select_one("a.gsc_a_ac")),
        "url": (
            urljoin(PROFILE_URL, title["href"])
            if title is not None and title.get("href")
            else None
        ),
    }


def _co_authors(soup) -> list[dict]:
    co_authors = []
    for item in soup.select("#gsc_rsb_co .gsc_rsb_a_desc")[:_MAX_CO_AUTHORS]:
        link = item.find("a", href=True)
        affiliation = item.select_one(".gsc_rsb_a_ext:not(.gsc_rsb_a_ext2)")
        user_id = scholar_user_id(urljoin(PROFILE_URL, link["href"])) if link else None
        co_authors.append(
            {
                "name": _text(link),
                "affiliation": _text(affiliation),
                "profile": profile_url(user_id) if user_id else None,
            }
        )
    return co_authors


def _text(element) -> str | None:
    if element is None:
        return None
    text = " ".join(element.get_text(" ", strip=True).split())
    # get_text(" ") spaces inline links apart: "Montreal , Mila" reads "Montreal, Mila".
    return re.sub(r" ([,.;:])", r"\1", text) or None


def _int(element) -> int | None:
    text = _text(element)
    return int(text) if text and text.isdigit() else None
