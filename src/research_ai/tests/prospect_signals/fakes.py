"""Stand-ins for X, xAI and Claude: no test calls any of them."""

from datetime import UTC, datetime, timedelta

from research_ai.services.prospect_signals.clients import GrokError, XClient, XError


def x_user(user_id: str, username: str, followers: int, bio: str = "") -> dict:
    return {
        "id": user_id,
        "username": username,
        "name": username.replace("_", " ").title(),
        "description": bio,
        "public_metrics": {"followers_count": followers},
        "verified_type": "blue",
        "profile_image_url": f"https://pbs.twimg.com/profile_images/{user_id}/a_normal.jpg",
    }


def recent_id(number: int, age: timedelta = timedelta(hours=1)) -> str:
    """The id X would give a post made ``age`` ago: ids hold their time."""
    made = datetime.now(tz=UTC) - age
    return str(((int(made.timestamp() * 1000) - 1288834974657) << 22) + number)


def x_post(post_id: str, author_id: str, text: str = "A post.") -> dict:
    return {
        "id": post_id,
        "author_id": author_id,
        "text": text,
        "created_at": "2026-12-01T10:00:00.000Z",
        "public_metrics": {"like_count": 7},
    }


class FakeX(XClient):
    """X with a fixed set of posts.

    A watchlist query (``from:``) returns the posts of the authors it names,
    an intent query the ``intent`` posts; only posts newer than ``since_id``
    and older than ``until_id``, newest first, on one page unless
    ``page_size`` splits them. ``lookup`` holds the posts read by id; a user
    lookup finds ``users`` by handle. ``refuse`` makes every request fail
    with that error.
    """

    def __init__(
        self,
        *,
        users: list[dict],
        watchlist: list[dict] = (),
        intent: list[dict] = (),
        lookup: list[dict] = (),
        refuse: XError | None = None,
        page_size: int | None = None,
    ):
        super().__init__("test-token")
        self.users = {user["id"]: user for user in users}
        self.watchlist = list(watchlist)
        self.intent = list(intent)
        self.lookup = {post["id"]: post for post in lookup}
        self.refuse = refuse
        self.page_size = page_size
        self.calls: list[tuple[str, dict]] = []

    def get(self, path: str, params: dict) -> dict:
        self.calls.append((path, dict(params)))
        if self.refuse is not None:
            raise self.refuse
        if path == "tweets":
            data = [
                self.lookup[i] for i in params["ids"].split(",") if i in self.lookup
            ]
            return self._page(data)
        if path == "users/by":
            known = {u["username"].lower(): u for u in self.users.values()}
            handles = params["usernames"].split(",")
            reply = {"data": [known[h.lower()] for h in handles if h.lower() in known]}
            missing = [h for h in handles if h.lower() not in known]
            if missing:
                reply["errors"] = [
                    {"value": h, "parameter": "usernames", "title": "Not Found Error"}
                    for h in missing
                ]
            return reply
        query = params["query"]
        if "from:" in query:
            if "is:reply" in query and "-is:reply" not in query:
                data = []
            else:
                data = [
                    post
                    for post in self.watchlist
                    if f"from:{self.users[post['author_id']]['username']}" in query
                ]
        else:
            data = list(self.intent)
        since = int(params.get("since_id") or 0)
        until = int(params.get("until_id") or 0)
        data = sorted(
            (
                post
                for post in data
                if int(post["id"]) > since and (not until or int(post["id"]) < until)
            ),
            key=lambda post: int(post["id"]),
            reverse=True,
        )
        start = int(params.get("next_token") or 0)
        end = start + (self.page_size or len(data))
        shown = data[start:end]
        page = self._page(shown)
        page["meta"] = {"result_count": len(shown)}
        if shown:
            page["meta"]["newest_id"] = shown[0]["id"]
            page["meta"]["oldest_id"] = shown[-1]["id"]
        if end < len(data):
            page["meta"]["next_token"] = str(end)
        return page

    def _page(self, data: list[dict]) -> dict:
        authors = {post["author_id"] for post in data}
        return {
            "data": data,
            "includes": {"users": [self.users[a] for a in authors if a in self.users]},
        }

    def searches(self) -> list[dict]:
        return [
            params for path, params in self.calls if path not in ("tweets", "users/by")
        ]

    def user_lookups(self) -> list[str]:
        return [
            params["usernames"] for path, params in self.calls if path == "users/by"
        ]

    def lookups(self) -> list[str]:
        return [params["ids"] for path, params in self.calls if path == "tweets"]


def grok_reply(text: str, ticks: int = 0) -> dict:
    return {
        "output": [
            {"type": "custom_tool_call", "call_id": "xs_1"},
            {"type": "message", "content": [{"type": "output_text", "text": text}]},
        ],
        "usage": {"cost_in_usd_ticks": ticks},
    }


class FakeGrok:
    """Grok answering per topic; a topic without an answer fails."""

    def __init__(self, replies: dict[str, dict]):
        self.replies = replies
        self.bodies: list[dict] = []

    def post(self, body: dict) -> dict:
        self.bodies.append(body)
        prompt = body["input"][0]["content"]
        for topic, reply in self.replies.items():
            if topic in prompt:
                return reply
        raise GrokError("HTTP 500")


def verdict(post_id: str, **overrides) -> dict:
    return {
        "post_id": post_id,
        "signal": "wish",
        "confidence": "high",
        "research_area": "ageing",
        "summary": "Wants a trial.",
        "evidence_quote": "someone should fund",
        "author_kind": "scientist",
        **overrides,
    }


class FakeClassifier:
    """Claude, with a verdict ready per post id; others are judged "none".
    The posts in ``skip`` get no verdict, as when their batch fails."""

    def __init__(self, verdicts: dict[str, dict] | None = None, skip=()):
        self.verdicts = verdicts or {}
        self.skip = set(skip)
        self.judged: list[str] = []

    def classify(self, posts: list[dict], *, until=None) -> dict[str, dict]:
        posts = [post for post in posts if post["id"] not in self.skip]
        self.judged += [post["id"] for post in posts]
        return {
            post["id"]: self.verdicts.get(post["id"])
            or verdict(post["id"], signal="none")
            for post in posts
        }


def sequential(calls):
    """``run_parallel`` without threads."""
    outcomes = []
    for call in calls:
        try:
            outcomes.append(call())
        except Exception as exc:  # noqa: BLE001
            outcomes.append(exc)
    return outcomes
