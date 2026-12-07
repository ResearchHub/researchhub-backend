from django.test import TestCase
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from feed.views.common import FeedPagination
from user.models import User
from user.tests.helpers import create_random_authenticated_user


def _paginate(object_list, params):
    """Paginate `object_list` for a request with `params`, as feed views do."""
    paginator = FeedPagination()
    request = Request(APIRequestFactory().get("/api/feed/", params))
    page = paginator.paginate_queryset(object_list, request)
    return paginator.get_paginated_response(page).data


class FeedPaginationTests(TestCase):
    def test_links_the_next_page_only_when_rows_follow(self):
        cases = [
            # name, rows, page, results, next link
            (
                "more rows follow",
                5,
                1,
                [0, 1],
                "http://testserver/api/feed/?page=2&page_size=2",
            ),
            ("full last page", 4, 2, [2, 3], None),
            ("partial last page", 3, 2, [2], None),
            ("no rows", 0, 1, [], None),
        ]
        for name, row_count, page, want_results, want_next in cases:
            with self.subTest(name):
                # Act
                data = _paginate(list(range(row_count)), {"page": page, "page_size": 2})

                # Assert
                self.assertEqual(data["results"], want_results)
                self.assertEqual(data["next"], want_next)

    def test_reads_a_page_in_one_query(self):
        # Arrange
        for i in range(3):
            create_random_authenticated_user(f"feed_pagination_{i}")
        users = User.objects.order_by("id")

        # Act
        # No COUNT query: the page's own query tells whether a next page exists.
        with self.assertNumQueries(1):
            data = _paginate(users, {"page": 1, "page_size": 2})

        # Assert
        self.assertEqual(len(data["results"]), 2)
        self.assertIsNotNone(data["next"])
