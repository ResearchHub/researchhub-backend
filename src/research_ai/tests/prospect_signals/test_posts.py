import unittest
from datetime import UTC, datetime

from research_ai.services.prospect_signals import posts
from research_ai.services.prospect_signals.clients import XClient
from research_ai.tests.prospect_signals.fakes import x_post, x_user

# Two watchlist posts, one with a long text; two intent posts, one by a small
# account.
SAMPLE = [
    {
        "source": "watchlist",
        "response": {
            "data": [
                x_post("1001", "u1", "Someone should fund a trial of this."),
                {
                    **x_post("1003", "u2", "Short version"),
                    "note_tweet": {"text": "Long version: my DMs are open."},
                },
            ],
            "includes": {
                "users": [
                    x_user("u1", "example_funder", 412_000),
                    x_user("u2", "example_founder", 96_000),
                ]
            },
        },
    },
    {
        "source": "intent",
        "response": {
            "data": [x_post("2001", "u3"), x_post("2008", "u4")],
            "includes": {
                "users": [
                    x_user("u3", "example_scientist", 50_000),
                    x_user("u4", "example_small", 900),
                ]
            },
        },
    },
]


def _verdict(**overrides):
    return {
        "post_id": "x",
        "signal": "wish",
        "confidence": "high",
        "research_area": "area",
        "summary": "a study",
        "evidence_quote": "quote",
        "author_kind": "other",
        **overrides,
    }


class QueryTests(unittest.TestCase):
    def test_watchlist_fetches_own_posts_unfiltered_and_replies_by_keyword(self):
        # Arrange
        handles = [f"account_number_{i:03d}" for i in range(60)]

        # Act
        queries = posts.watchlist_queries(handles, ["research", "clinical trial"])

        # Assert
        own = [q for q in queries if q.endswith(" -is:retweet -is:reply")]
        replies = [
            q for q in queries if q.endswith(' (research OR "clinical trial") is:reply')
        ]
        self.assertTrue(own and replies)
        self.assertEqual(len(own) + len(replies), len(queries))
        self.assertTrue(all(len(q) <= posts.X_MAX_QUERY_LENGTH for q in queries))
        self.assertEqual(sum(q.count("from:") for q in own), 60)
        self.assertEqual(sum(q.count("from:") for q in replies), 60)

    def test_watchlist_keywords_can_apply_to_every_post(self):
        # Act
        queries = posts.watchlist_queries(["a", "b"], ["research"], "all")

        # Assert
        self.assertEqual(queries, ["(from:a OR from:b) (research) -is:retweet"])

    def test_no_handles_means_no_watchlist_query(self):
        # Act / Assert
        self.assertEqual(posts.watchlist_queries([], ["research"]), [])

    def test_intent_queries_quote_phrases_and_fit(self):
        # Arrange
        phrases = [f"someone should fund study number {i}" for i in range(40)]

        # Act
        queries = posts.intent_queries(phrases, ["trial", "peer reviewed"], "en", True)

        # Assert
        self.assertTrue(all(len(q) <= posts.X_MAX_QUERY_LENGTH for q in queries))
        tail = ' (trial OR "peer reviewed") lang:en -is:retweet is:verified'
        self.assertTrue(all(q.endswith(tail) for q in queries))
        self.assertEqual(sum(q.count('"someone should fund') for q in queries), 40)

    def test_query_key_is_stable(self):
        # Act / Assert: the key the prototype stored its cursors under.
        self.assertEqual(posts.query_key("abc"), "a9993e364706")


class PostTests(unittest.TestCase):
    def test_post_carries_the_post_it_quotes(self):
        # Arrange
        page = {
            "data": [
                {
                    "id": "9",
                    "author_id": "u1",
                    "text": "Cant wait for the biology version of this",
                    "referenced_tweets": [{"type": "quoted", "id": "8"}],
                },
                {"id": "7", "author_id": "u1", "text": "No quote here"},
            ],
            "includes": {
                "users": [
                    {"id": "u1", "username": "example_investor"},
                    {"id": "u2", "username": "example_lab"},
                ],
                "tweets": [
                    {
                        "id": "8",
                        "author_id": "u2",
                        "text": "AI is now auditing",
                        "note_tweet": {"text": "AI is now auditing maths papers"},
                    }
                ],
            },
        }

        # Act
        quoting, plain = posts.posts_from_pages(
            [{"source": "watchlist", "response": page}]
        )

        # Assert
        self.assertEqual(
            quoting["context"],
            {
                "kind": "quote",
                "author": "example_lab",
                "text": "AI is now auditing maths papers",
            },
        )
        self.assertIsNone(plain["context"])

    def test_posts_carry_author_and_full_text(self):
        # Act
        by_id = {p["id"]: p for p in posts.posts_from_pages(SAMPLE)}

        # Assert
        self.assertEqual(len(by_id), 4)
        long_post = by_id["1003"]
        self.assertIn("my DMs are open", long_post["text"])
        self.assertEqual(long_post["url"], "https://x.com/example_founder/status/1003")
        self.assertEqual(long_post["author"]["followers"], 96_000)
        self.assertEqual(long_post["source"], "watchlist")

    def test_strangers_need_followers_and_seen_posts_are_skipped(self):
        # Arrange
        by_id = {p["id"]: p for p in posts.posts_from_pages(SAMPLE)}

        # Act / Assert
        self.assertTrue(posts.worth_judging(by_id["2001"], set(), 10_000))
        self.assertFalse(posts.worth_judging(by_id["2008"], set(), 10_000))
        self.assertFalse(posts.worth_judging(by_id["2001"], {"2001"}, 10_000))
        self.assertTrue(posts.worth_judging(by_id["1001"], set(), 10**9))


class GrokTests(unittest.TestCase):
    def test_grok_is_asked_for_the_days_up_to_and_including_today(self):
        # Arrange
        today = datetime(2026, 12, 7, 15, tzinfo=UTC)

        # Act
        body = posts.grok_request("ageing and longevity", 7, today)

        # Assert
        self.assertEqual(
            body["tools"],
            [{"type": "x_search", "from_date": "2026-11-30", "to_date": "2026-12-08"}],
        )
        self.assertIn("ageing and longevity", body["input"][0]["content"])
        self.assertIn("10,000 followers", body["input"][0]["content"])

    def test_grok_post_ids_come_from_its_reply_only_in_order_once_each(self):
        # Arrange
        reply = {
            "output": [
                {
                    "type": "message",
                    "content": [
                        {
                            "type": "output_text",
                            "text": "1. https://x.com/example_funder/status/31 "
                            "[[1]](https://x.com/i/status/31)\n"
                            "2. https://twitter.com/example_scientist/status/32?s=20 "
                            "and https://x.com/a/status/33",
                        }
                    ],
                }
            ],
            "citations": ["https://x.com/i/status/99"],
        }

        # Act / Assert
        self.assertEqual(posts.grok_post_ids(reply, limit=25), ["31", "32", "33"])
        self.assertEqual(posts.grok_post_ids(reply, limit=2), ["31", "32"])
        self.assertEqual(posts.grok_post_ids({"output": []}, limit=25), [])


class LeadTests(unittest.TestCase):
    def test_leads_drop_guesses_and_rank_wishes_above_interest(self):
        # Arrange
        read = posts.posts_from_pages(SAMPLE)
        verdicts = {
            # Interest from the biggest, best-placed account still ranks below
            # a wish.
            "1001": _verdict(signal="interest", author_kind="funder_or_investor"),
            "2001": _verdict(author_kind="scientist"),
            "1003": _verdict(confidence="low"),
            "2008": _verdict(signal="none"),
        }

        # Act
        leads = posts.build_leads(read, verdicts)

        # Assert
        self.assertEqual(
            [(lead["id"], lead["signal"]) for lead in leads],
            [("2001", "wish"), ("1001", "interest")],
        )

    def test_wish_leads_rank_watchlist_funders_first(self):
        # Arrange
        read = posts.posts_from_pages(SAMPLE)
        verdicts = {
            "2001": _verdict(author_kind="scientist"),
            "1001": _verdict(author_kind="funder_or_investor"),
        }

        # Act
        leads = posts.build_leads(read, verdicts)

        # Assert
        self.assertEqual([lead["id"] for lead in leads], ["1001", "2001"])
        # 10 wish + 3 watchlist + 2 high + 2 funder + log10(412,000)
        self.assertAlmostEqual(leads[0]["score"], 22.61, places=2)


class PagingX(XClient):
    """Two pages of 10 posts, newest first, then no more."""

    def __init__(self):
        super().__init__("test-token")
        self.calls = []

    def get(self, path, params):
        self.calls.append(dict(params))
        first = "next_token" not in params
        ids = range(120, 110, -1) if first else range(110, 100, -1)
        meta = {"result_count": 10, "newest_id": str(ids[0])}
        if first:
            meta["next_token"] = "page2"
        return {"data": [{"id": str(i)} for i in ids], "meta": meta}


class SearchRecentTests(unittest.TestCase):
    def test_pages_until_done(self):
        # Arrange
        x = PagingX()

        # Act
        pages = list(x.search_recent("q", "99", limit=200))

        # Assert
        self.assertEqual(len(pages), 2)
        self.assertEqual(x.calls[0]["since_id"], "99")
        self.assertEqual(x.calls[0]["max_results"], 100)
        self.assertEqual(x.calls[1]["next_token"], "page2")

    def test_stops_at_the_post_limit(self):
        # Arrange
        x = PagingX()

        # Act
        pages = list(x.search_recent("q", None, limit=10))

        # Assert
        self.assertEqual(len(pages), 1)
        self.assertEqual(x.calls[0]["max_results"], 10)
        self.assertNotIn("since_id", x.calls[0])

    def test_looks_posts_up_a_hundred_at_a_time(self):
        # Arrange
        x = PagingX()

        # Act
        list(x.lookup_posts([str(i) for i in range(150)]))

        # Assert
        self.assertEqual([len(c["ids"].split(",")) for c in x.calls], [100, 50])
        self.assertIn("expansions", x.calls[0])
