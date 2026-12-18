import sys

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from discussion.constants.flag_reasons import SPAM
from discussion.models import Flag
from paper.tests.helpers import add_to_journal, create_paper
from user.models import Verdict
from user.tests.helpers import create_random_authenticated_user

# Without a bound, the requesting user's flag embedded its verdict, which
# embedded the flag again, until the interpreter was out of stack. Updating a
# paper measures 34 queries and reading it for the expert finder 23.
MAX_QUERIES = 60

# The process-wide limit is 100,000 (a dependency raises it), which turns a
# cycle into minutes of work. A low limit makes it fail in seconds instead.
RECURSION_LIMIT = 3000

USER_FLAG_FIELDS = {
    "id",
    "content_type",
    "created_by",
    "created_date",
    "object_id",
    "reason",
    "reason_choice",
    "reason_memo",
}


class PaperUserFlagWithVerdictTests(APITestCase):
    """Views that return the requesting user's own flag on a paper.

    The flag here already has a verdict: another moderator dismissed it and
    left the paper up.
    """

    def setUp(self):
        self.addCleanup(sys.setrecursionlimit, sys.getrecursionlimit())
        sys.setrecursionlimit(RECURSION_LIMIT)

        self.flagger = create_random_authenticated_user(
            "user_flag_flagger", moderator=True
        )
        self.reviewer = create_random_authenticated_user(
            "user_flag_reviewer", moderator=True
        )
        self.paper = add_to_journal(create_paper(uploaded_by=self.reviewer))
        self.flag = Flag.objects.create(
            created_by=self.flagger,
            content_type=ContentType.objects.get_for_model(self.paper),
            object_id=self.paper.id,
            reason_choice=SPAM,
        )
        Verdict.objects.create(
            created_by=self.reviewer,
            flag=self.flag,
            verdict_choice=SPAM,
            is_content_removed=False,
        )
        self.client.force_authenticate(self.flagger)

    def _assert_own_flag(self, user_flag):
        self.assertEqual(set(user_flag), USER_FLAG_FIELDS)
        self.assertEqual(user_flag["id"], self.flag.id)
        self.assertEqual(user_flag["created_by"], self.flagger.id)
        self.assertEqual(user_flag["object_id"], self.paper.id)
        self.assertEqual(user_flag["content_type"]["name"], "paper")
        self.assertEqual(user_flag["reason_choice"], SPAM)

    def test_update_returns_the_flag_of_the_user_who_flagged_the_paper(self):
        # Arrange
        url = f"/api/paper/{self.paper.id}/"

        # Act
        with CaptureQueriesContext(connection) as queries:
            response = self.client.patch(url, {"title": "New title"}, format="json")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertLess(len(queries), MAX_QUERIES)
        self._assert_own_flag(response.data["user_flag"])

    def test_expert_finder_work_returns_the_flag_of_the_user_who_flagged_it(self):
        # Arrange
        url = f"/api/research_ai/expert-finder/work/{self.paper.unified_document_id}/"

        # Act
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url)

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertLess(len(queries), MAX_QUERIES)
        self.assertEqual(response.data["work"]["id"], self.paper.id)
        self._assert_own_flag(response.data["work"]["user_flag"])

    def test_user_who_did_not_flag_the_paper_gets_no_flag(self):
        # Arrange
        self.client.force_authenticate(self.reviewer)
        url = f"/api/paper/{self.paper.id}/"

        # Act
        response = self.client.patch(url, {"title": "New title"}, format="json")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data["user_flag"])
