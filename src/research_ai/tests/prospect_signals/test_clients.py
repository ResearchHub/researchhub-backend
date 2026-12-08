from unittest import TestCase
from unittest.mock import Mock, patch

import requests

from research_ai.services.prospect_signals.clients import (
    X_MAX_IDS_PER_LOOKUP,
    XAI_RESPONSES_URL,
    GrokClient,
    GrokError,
    XClient,
    XError,
    XRateLimitedError,
)


def _response(status=200, body=None, text="", headers=None):
    response = Mock(status_code=status, text=text, headers=headers or {})
    response.json.return_value = body or {}
    return response


def _page(count, next_token=None):
    meta = {"result_count": count}
    if next_token:
        meta["next_token"] = next_token
    return _response(body={"data": [], "meta": meta})


class XClientTests(TestCase):
    def test_search_follows_pages_until_the_query_is_drained(self):
        # Arrange
        pages = [_page(100, next_token="more"), _page(40)]

        # Act
        with patch.object(requests, "get", side_effect=pages) as get:
            read = list(XClient("test-token").search_recent("from:ex_funder", "9", 500))

        # Assert
        self.assertEqual(len(read), 2)
        first, second = (call.kwargs for call in get.call_args_list)
        self.assertTrue(get.call_args_list[0].args[0].endswith("/tweets/search/recent"))
        self.assertEqual(first["headers"]["Authorization"], "Bearer test-token")
        self.assertEqual(second["params"]["since_id"], "9")
        self.assertEqual(second["params"]["next_token"], "more")

    def test_search_stops_at_the_limit_with_pages_left(self):
        # Arrange
        pages = [_page(100, next_token="more"), _page(20, next_token="more still")]

        # Act
        with patch.object(requests, "get", side_effect=pages) as get:
            read = list(XClient("test-token").search_recent("a phrase", None, 120))

        # Assert: the second page asks only for what the limit leaves.
        self.assertEqual(len(read), 2)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args.kwargs["params"]["max_results"], 20)
        self.assertNotIn("since_id", get.call_args.kwargs["params"])

    def test_lookup_asks_for_at_most_100_posts_a_request(self):
        # Arrange
        ids = [str(i) for i in range(X_MAX_IDS_PER_LOOKUP + 1)]

        # Act
        with patch.object(requests, "get", return_value=_response()) as get:
            read = list(XClient("test-token").lookup_posts(ids))

        # Assert
        self.assertEqual(len(read), 2)
        self.assertEqual(get.call_args.kwargs["params"]["ids"], ids[-1])

    def test_a_rate_limit_is_its_own_error(self):
        # Arrange
        limited = _response(429, headers={"x-rate-limit-reset": "1796750000"})
        client = XClient("test-token")

        # Act
        with (
            patch.object(requests, "get", return_value=limited),
            self.assertRaises(XRateLimitedError) as raised,
        ):
            client.get("tweets", {})

        # Assert
        self.assertIn("1796750000", str(raised.exception))

    def test_a_refusal_and_a_network_failure_are_x_errors(self):
        # Arrange
        refused = _response(401, text="Unauthorized")
        client = XClient("test-token")

        # Act
        with (
            patch.object(requests, "get", return_value=refused),
            self.assertRaises(XError) as refusal,
        ):
            client.get("tweets", {})
        with (
            patch.object(requests, "get", side_effect=requests.ConnectionError("x")),
            self.assertRaises(XError) as failure,
        ):
            client.get("tweets", {})

        # Assert
        self.assertEqual(str(refusal.exception), "HTTP 401: Unauthorized")
        self.assertEqual(str(failure.exception), "network error: ConnectionError")


class GrokClientTests(TestCase):
    def test_posts_the_body_with_the_key(self):
        # Arrange
        answer = _response(body={"output": []})

        # Act
        with patch.object(requests, "post", return_value=answer) as post:
            reply = GrokClient("test-key").post({"model": "grok"})

        # Assert
        self.assertEqual(reply, {"output": []})
        self.assertEqual(post.call_args.args[0], XAI_RESPONSES_URL)
        self.assertEqual(post.call_args.kwargs["json"], {"model": "grok"})
        self.assertEqual(
            post.call_args.kwargs["headers"]["Authorization"], "Bearer test-key"
        )

    def test_a_refusal_and_a_network_failure_are_grok_errors(self):
        # Arrange
        client = GrokClient("test-key")

        # Act
        with (
            patch.object(requests, "post", return_value=_response(500, text="down")),
            self.assertRaises(GrokError) as refusal,
        ):
            client.post({})
        with (
            patch.object(requests, "post", side_effect=requests.Timeout("slow")),
            self.assertRaises(GrokError) as failure,
        ):
            client.post({})

        # Assert
        self.assertEqual(str(refusal.exception), "HTTP 500: down")
        self.assertEqual(str(failure.exception), "network error: Timeout")
