"""The parts of a run that need neither X nor a model: the search queries,
flattening X's replies into posts, Grok's request and reply, and ranking."""

import hashlib
import html
import math
import re
from datetime import UTC, datetime, timedelta

from research_ai.services.prospect_signals import config

# Recent search rejects longer queries below Enterprise access.
X_MAX_QUERY_LENGTH = 512


# --- Queries ------------------------------------------------------------------


def _term(text: str) -> str:
    """Quote a search term that is more than one word."""
    return f'"{text}"' if " " in text else text


def _or_groups(terms: list[str], room: int) -> list[str]:
    """Split terms into ``(a OR b ...)`` groups that each fit in ``room``
    characters."""
    groups: list[str] = []
    current: list[str] = []
    for term in terms:
        candidate = current + [term]
        if current and len("(" + " OR ".join(candidate) + ")") > room:
            groups.append("(" + " OR ".join(current) + ")")
            current = [term]
        else:
            current = candidate
    if current:
        groups.append("(" + " OR ".join(current) + ")")
    return groups


def watchlist_queries(
    handles: list[str], keywords: list[str], keywords_apply_to: str = "replies"
) -> list[str]:
    """Queries for posts by watchlist accounts.

    With ``keywords_apply_to`` "replies", their own posts and quote posts are
    all fetched, and replies only when they contain a keyword: a wish is often
    a few plain words over a quoted post ("can't wait for the biology version
    of this"), while replies are many and mostly banter. "all" applies the
    keywords to every post, which costs far less and misses those.
    """
    if not handles:
        return []
    authors = [f"from:{h.lstrip('@')}" for h in handles]

    def queries(tail: str) -> list[str]:
        room = X_MAX_QUERY_LENGTH - len(tail)
        return [group + tail for group in _or_groups(authors, room)]

    if not keywords:
        return queries(" -is:retweet")
    words = " (" + " OR ".join(_term(k) for k in keywords) + ")"
    if keywords_apply_to == "all":
        return queries(words + " -is:retweet")
    return queries(" -is:retweet -is:reply") + queries(words + " is:reply")


def intent_queries(
    phrases: list[str], context: list[str], lang: str, verified_only: bool
) -> list[str]:
    """Queries for posts by anyone that contain an intent phrase.

    With ``context``, a post must also contain one of those words. Phrases like
    "someone should study" are mostly said about pets and politicians, and X
    charges for those posts too.
    """
    if not phrases:
        return []
    tail = f" lang:{lang} -is:retweet" + (" is:verified" if verified_only else "")
    if context:
        tail = " (" + " OR ".join(_term(c) for c in context) + ")" + tail
    room = X_MAX_QUERY_LENGTH - len(tail)
    return [group + tail for group in _or_groups([f'"{p}"' for p in phrases], room)]


# X's post ids hold the time they were made: milliseconds since this moment,
# above the 22 low bits.
_X_EPOCH_MS = 1288834974657


def posted_at(post_id: str) -> datetime:
    """When the post with this id was made."""
    return datetime.fromtimestamp(((int(post_id) >> 22) + _X_EPOCH_MS) / 1000, tz=UTC)


def query_key(query: str) -> str:
    return hashlib.sha1(query.encode()).hexdigest()[:12]


# --- Grok ---------------------------------------------------------------------

GROK_PROMPT = """\
Search X for posts made from {from_date} to {until_date} in this area: {topic}.

I am looking for posts in which the author, speaking for themselves, says \
that a specific piece of scientific or medical research should be done, \
funded, replicated or tested, says they would pay for or back it, or calls a \
specific research question neglected or unsolved. The wording does not \
matter and is often not explicit: many are a short remark over a quoted post, \
such as "can't wait for the biology version of this" or "why has nobody run \
this trial?". Search by meaning with several different phrasings, and read \
the quoted post when a remark depends on it. Do not rely on keyword search \
alone.

Keep only authors with reach or means: investors, founders, executives, \
philanthropists, and well-known scientists, doctors and science writers, \
with roughly {min_followers} followers or more. Leave out news outlets, \
journals, institutions and brands, people asking for money for their own \
work, announcements of papers, products or grant rounds, and jokes.

List at most {max_posts} posts, the strongest first. For each give its URL in \
the form https://x.com/<handle>/status/<id> and one line on what the author \
wants. Include a post when you are unsure; someone else checks each one. If \
you find none, say so, and never invent a URL."""

_STATUS_URL = re.compile(r"(?:x|twitter)\.com/\w+/status/(\d+)")


def grok_request(topic: str, days: int, today: datetime) -> dict:
    """The xAI Responses API body that has Grok search X for one topic over
    the last ``days`` days."""
    # Grok reads the range from 00:00 UTC on from_date up to, not including,
    # to_date, so tomorrow's date takes in today.
    from_date = (today - timedelta(days=days)).date().isoformat()
    to_date = (today + timedelta(days=1)).date().isoformat()
    prompt = GROK_PROMPT.format(
        topic=topic,
        from_date=from_date,
        until_date=today.date().isoformat(),
        min_followers=f"{config.MIN_FOLLOWERS:,}",
        max_posts=config.GROK_MAX_POSTS_PER_TOPIC,
    )
    return {
        "model": config.GROK_MODEL,
        "input": [{"role": "user", "content": prompt}],
        "tools": [{"type": "x_search", "from_date": from_date, "to_date": to_date}],
        # Each turn can run several searches, and Grok bills every post read.
        "max_turns": config.GROK_MAX_TURNS,
    }


def grok_answer(response: dict) -> str:
    """The text of Grok's reply, with its inline citation links."""
    return "\n".join(
        part.get("text", "")
        for item in response.get("output") or []
        if item.get("type") == "message"
        for part in item.get("content") or []
        if part.get("type") == "output_text"
    )


def grok_post_ids(response: dict, limit: int) -> list[str]:
    """Ids of the posts Grok's reply names, in the order it names them.

    Only the reply counts. The response also lists every post Grok read along
    the way (``citations``), which is several times as many and mostly noise.
    """
    ids = dict.fromkeys(_STATUS_URL.findall(grok_answer(response)))
    return list(ids)[:limit]


# --- Posts --------------------------------------------------------------------


def _full_text(post: dict) -> str:
    """The post's text as its author wrote it. X escapes ``&``, ``<`` and
    ``>`` in post text (``&amp;``), and the page shows text as it is stored.
    Posts over 280 characters carry their full text in note_tweet."""
    text = (post.get("note_tweet") or {}).get("text") or post.get("text", "")
    return html.unescape(text)


def _avatar_url(user: dict) -> str:
    """The user's profile picture at 73 pixels: X gives the 48-pixel one,
    which blurs on the page."""
    return user.get("profile_image_url", "").replace("_normal.", "_bigger.")


def _context(post: dict, included: dict, users: dict) -> dict | None:
    """The post this one quotes, or else the one it replies to, when X sent
    it."""
    refs = {r["type"]: r["id"] for r in post.get("referenced_tweets") or []}
    for ref_type, kind in (("quoted", "quote"), ("replied_to", "reply")):
        other = included.get(refs.get(ref_type))
        if other:
            author = users.get(other.get("author_id"), {})
            return {
                "kind": kind,
                "author": author.get("username", ""),
                "author_name": author.get("name", ""),
                "text": _full_text(other),
            }
    return None


def posts_from_pages(pages: list[dict]) -> list[dict]:
    """Flatten X responses into one dict per post, with its author.

    ``pages`` is ``[{"source": ..., "response": <X's reply>}]``; a post in
    several keeps the source of the first.
    """
    posts = {}
    for entry in pages:
        response = entry["response"]
        includes = response.get("includes", {})
        users = {u["id"]: u for u in includes.get("users", [])}
        included = {t["id"]: t for t in includes.get("tweets", [])}
        for post in response.get("data", []):
            user = users.get(post.get("author_id"), {})
            username = user.get("username", "")
            verified = user.get("verified_type") or (
                "blue" if user.get("verified") else "none"
            )
            posts.setdefault(
                post["id"],
                {
                    "id": post["id"],
                    "text": _full_text(post),
                    "context": _context(post, included, users),
                    "created_at": post.get("created_at"),
                    "likes": post.get("public_metrics", {}).get("like_count", 0),
                    "url": f"https://x.com/{username or 'i'}/status/{post['id']}",
                    "source": entry["source"],
                    "author": {
                        "username": username,
                        "name": user.get("name", ""),
                        "bio": user.get("description", ""),
                        "avatar_url": _avatar_url(user),
                        "followers": user.get("public_metrics", {}).get(
                            "followers_count", 0
                        ),
                        "verified": verified,
                    },
                },
            )
    return list(posts.values())


def worth_judging(post: dict, seen: set[str], min_followers: int) -> bool:
    """Watchlist authors are already vetted; strangers need an audience."""
    if post["id"] in seen:
        return False
    return post["source"] == "watchlist" or post["author"]["followers"] >= min_followers


# --- Leads --------------------------------------------------------------------

_SIGNAL_POINTS = {"wish": 10, "interest": 0}
_CONFIDENCE_POINTS = {"high": 2, "medium": 1, "low": 0}
_KIND_POINTS = {
    "funder_or_investor": 2,
    "founder_or_executive": 2,
    "scientist": 1,
    "clinician": 1,
}


def lead_score(post: dict, verdict: dict) -> float:
    """Rank leads: wishes above interest, then who the author is, how clear
    the post is and how many follow them."""
    return (
        _SIGNAL_POINTS[verdict["signal"]]
        + (3 if post["source"] == "watchlist" else 0)
        + _CONFIDENCE_POINTS[verdict["confidence"]]
        + _KIND_POINTS.get(verdict["author_kind"], 0)
        + math.log10(max(post["author"]["followers"], 1))
    )


def build_leads(posts: list[dict], verdicts: dict[str, dict]) -> list[dict]:
    """Posts judged a wish or interest with medium or high confidence, best
    first."""
    leads = []
    for post in posts:
        verdict = verdicts.get(post["id"])
        if verdict and verdict["signal"] != "none" and verdict["confidence"] != "low":
            fields = {k: v for k, v in verdict.items() if k != "post_id"}
            score = round(lead_score(post, verdict), 2)
            leads.append({**post, **fields, "score": score})
    return sorted(leads, key=lambda lead: lead["score"], reverse=True)
