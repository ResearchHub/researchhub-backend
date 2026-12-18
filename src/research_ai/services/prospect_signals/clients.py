"""The X API v2 and xAI Responses API calls a prospect signals run makes."""

from collections.abc import Iterator

import requests

X_API = "https://api.x.com/2"
# The fields every user is read with, by post and by handle alike.
X_USER_FIELDS = {
    "user.fields": (
        "name,username,description,public_metrics,verified,verified_type,"
        "profile_image_url"
    ),
}
# The fields every post is read with, by search and by id alike.
X_POST_FIELDS = {
    "tweet.fields": (
        "created_at,public_metrics,author_id,lang,note_tweet,referenced_tweets"
    ),
    # The quoted or replied-to post comes back too: without it "the biology
    # version of this" means nothing.
    "expansions": "author_id,referenced_tweets.id,referenced_tweets.id.author_id",
    **X_USER_FIELDS,
}
X_MAX_IDS_PER_LOOKUP = 100
X_TIMEOUT_SECONDS = 30

XAI_RESPONSES_URL = "https://api.x.ai/v1/responses"
# xAI reports what a request cost, tokens and searches together, in
# ``usage.cost_in_usd_ticks``.
XAI_TICKS_PER_USD = 10_000_000_000
# A search of several turns takes minutes.
XAI_TIMEOUT_SECONDS = 600

_USER_AGENT = "prospect-signals"


class XError(Exception):
    """X refused a request; the run skips that query."""


class XRateLimitedError(XError):
    """X asked us to wait; the run stops collecting."""


class GrokError(Exception):
    """xAI refused or failed a request; the run skips that topic."""


class XClient:
    """X's recent search and post lookup, with an app bearer token."""

    def __init__(self, token: str):
        self._token = token

    def get(self, path: str, params: dict) -> dict:
        try:
            response = requests.get(
                f"{X_API}/{path}",
                params=params,
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "User-Agent": _USER_AGENT,
                },
                timeout=X_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            raise XError(f"network error: {type(exc).__name__}") from exc
        if response.status_code == 429:
            reset = response.headers.get("x-rate-limit-reset")
            raise XRateLimitedError(f"rate limited until {reset}")
        if response.status_code >= 400:
            raise XError(f"HTTP {response.status_code}: {response.text[:300]}")
        return response.json()

    def search_recent(
        self,
        query: str,
        since_id: str | None,
        limit: int,
        until_id: str | None = None,
    ) -> Iterator[dict]:
        """Yield pages of X's recent search, newest first, up to ``limit``
        posts: those newer than ``since_id`` and older than ``until_id``."""
        params = {"query": query, **X_POST_FIELDS}
        if since_id:
            params["since_id"] = since_id
        if until_id:
            params["until_id"] = until_id
        read = 0
        while read < limit:
            # X accepts 10 to 100 per page.
            params["max_results"] = max(10, min(100, limit - read))
            page = self.get("tweets/search/recent", params)
            yield page
            meta = page.get("meta", {})
            read += meta.get("result_count", 0)
            if not meta.get("next_token"):
                return
            params["next_token"] = meta["next_token"]

    def lookup_posts(self, ids: list[str]) -> Iterator[dict]:
        """Yield X's own record of each post, in the shape recent search
        returns."""
        for start in range(0, len(ids), X_MAX_IDS_PER_LOOKUP):
            chunk = ids[start : start + X_MAX_IDS_PER_LOOKUP]
            yield self.get("tweets", {"ids": ",".join(chunk), **X_POST_FIELDS})

    def lookup_users(self, handles: list[str]) -> Iterator[dict]:
        """Yield X's replies for these handles, a hundred at a time: the
        users X knows in ``data``, the rest in ``errors``."""
        for start in range(0, len(handles), X_MAX_IDS_PER_LOOKUP):
            chunk = handles[start : start + X_MAX_IDS_PER_LOOKUP]
            yield self.get(
                "users/by",
                {"usernames": ",".join(chunk), **X_USER_FIELDS},
            )


class GrokClient:
    """xAI's Responses API, for Grok's search of X."""

    def __init__(self, api_key: str):
        self._api_key = api_key

    def post(self, body: dict) -> dict:
        try:
            response = requests.post(
                XAI_RESPONSES_URL,
                json=body,
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "User-Agent": _USER_AGENT,
                },
                timeout=XAI_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            raise GrokError(f"network error: {type(exc).__name__}") from exc
        if response.status_code >= 400:
            raise GrokError(f"HTTP {response.status_code}: {response.text[:300]}")
        return response.json()
