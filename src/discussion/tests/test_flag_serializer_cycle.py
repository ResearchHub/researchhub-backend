import sys

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from discussion.constants.flag_reasons import SPAM
from discussion.models import Flag
from discussion.serializers import SERIALIZING_FLAG_CONTEXT_KEY, DynamicFlagSerializer
from paper.tests.helpers import create_paper
from user.models import Verdict
from user.serializers import DynamicVerdictSerializer
from user.tests.helpers import create_random_default_user

# The unbounded cycle ran until the interpreter was out of stack. A flag on a
# paper with a verdict measures 48 queries; the ceiling leaves room for fields
# added later without letting another level through.
MAX_QUERIES = 100

# The process-wide limit is 100,000 (a dependency raises it), which turns a
# cycle into minutes of work. A low limit makes it fail in seconds instead.
RECURSION_LIMIT = 3000


def _create_flag(created_by, item):
    return Flag.objects.create(
        created_by=created_by,
        content_type=ContentType.objects.get_for_model(item),
        object_id=item.id,
        reason_choice=SPAM,
    )


class FlagVerdictCycleTests(TestCase):
    """A flag and its verdict embed each other one level deep."""

    def setUp(self):
        self.addCleanup(sys.setrecursionlimit, sys.getrecursionlimit())
        sys.setrecursionlimit(RECURSION_LIMIT)

        self.flagger = create_random_default_user("flag_cycle_flagger")
        self.moderator = create_random_default_user(
            "flag_cycle_moderator", moderator=True
        )
        self.paper = create_paper(uploaded_by=self.flagger)
        self.flag = _create_flag(self.flagger, self.paper)
        self.verdict = Verdict.objects.create(
            created_by=self.moderator,
            flag=self.flag,
            verdict_choice=SPAM,
            is_content_removed=False,
        )

    def test_flag_without_field_context_embeds_its_verdict_once(self):
        # Arrange
        serializer = DynamicFlagSerializer(self.flag)

        # Act
        with CaptureQueriesContext(connection) as queries:
            data = serializer.data

        # Assert
        self.assertLess(len(queries), MAX_QUERIES)
        self.assertEqual(data["id"], self.flag.id)
        self.assertEqual(data["item"]["id"], self.paper.id)
        self.assertEqual(data["flagged_by"]["id"], self.flagger.id)
        self.assertEqual(data["verdict"]["id"], self.verdict.id)
        self.assertEqual(data["verdict"]["verdict_choice"], SPAM)
        self.assertEqual(data["verdict"]["created_by"]["id"], self.moderator.id)
        self.assertEqual(data["verdict"]["flag"], {"id": self.flag.id})

    def test_verdict_without_field_context_embeds_its_flag_once(self):
        # Arrange
        serializer = DynamicVerdictSerializer(self.verdict)

        # Act
        with CaptureQueriesContext(connection) as queries:
            data = serializer.data

        # Assert
        self.assertLess(len(queries), MAX_QUERIES)
        self.assertEqual(data["id"], self.verdict.id)
        self.assertEqual(data["flag"]["id"], self.flag.id)
        self.assertEqual(data["flag"]["item"]["id"], self.paper.id)
        self.assertEqual(data["flag"]["verdict"]["id"], self.verdict.id)
        self.assertEqual(data["flag"]["verdict"]["flag"], {"id": self.flag.id})

    def test_flag_without_verdict_is_unchanged(self):
        # Arrange
        other_paper = create_paper(uploaded_by=self.flagger)
        flag = _create_flag(self.flagger, other_paper)

        # Act
        data = DynamicFlagSerializer(flag).data

        # Assert
        self.assertEqual(data["item"]["id"], other_paper.id)
        self.assertIsNone(data["verdict"])

    def test_every_flag_in_a_list_is_serialized_in_full(self):
        # Arrange
        other_paper = create_paper(uploaded_by=self.flagger)
        other_flag = _create_flag(self.flagger, other_paper)
        context = {}

        # Act
        data = DynamicFlagSerializer(
            [self.flag, other_flag], many=True, context=context
        ).data

        # Assert
        self.assertEqual(data[0]["item"]["id"], self.paper.id)
        self.assertEqual(data[0]["verdict"]["flag"], {"id": self.flag.id})
        self.assertEqual(data[1]["item"]["id"], other_paper.id)
        self.assertEqual(data[1]["reason_choice"], SPAM)
        self.assertNotIn(SERIALIZING_FLAG_CONTEXT_KEY, context)

    def test_requested_verdict_fields_are_unchanged(self):
        # Arrange
        context = {
            "dis_dfs_get_verdict": {
                "_include_fields": ["verdict_choice", "created_by", "created_date"]
            },
            "usr_dvs_get_created_by": {"_include_fields": ["id", "first_name"]},
        }

        # Act
        data = DynamicFlagSerializer(
            self.flag, context=context, _include_fields=["id", "verdict"]
        ).data

        # Assert
        self.assertEqual(set(data), {"id", "verdict"})
        self.assertEqual(
            set(data["verdict"]), {"verdict_choice", "created_by", "created_date"}
        )
        self.assertEqual(
            data["verdict"]["created_by"],
            {"id": self.moderator.id, "first_name": self.moderator.first_name},
        )

    def test_marker_is_cleared_when_a_field_raises(self):
        # Arrange
        context = {}
        serializer = DynamicFlagSerializer(self.flag, context=context)
        serializer.get_hubs = None  # calling it raises TypeError

        # Act
        with self.assertRaises(TypeError):
            _ = serializer.data

        # Assert
        self.assertNotIn(SERIALIZING_FLAG_CONTEXT_KEY, context)
