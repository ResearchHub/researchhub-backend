from unittest.mock import Mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from research_ai.models import AgentConversation, AgentExecution, AgentFile
from research_ai.services.recruiting_chat.list_tools import SET_LIST
from research_ai.services.recruiting_chat.recall_eval import (
    RecallCase,
    RecruitingRecallEval,
)
from research_ai.tests.agent.persistence_test_helpers import (
    FakeProvider,
    text_turn,
    tool_turn,
)
from research_ai.tests.recruiting_chat.test_recruiting_chat_service import (
    MODEL_SETTINGS,
    _openalex,
)

CASE = {
    "name": "spike-sorting",
    "message": "",
    "files": [
        {"filename": "jd.txt", "text": "Hiring an electrophysiologist."},
        {
            "filename": "example-cv.pdf",
            "content_type": "application/pdf",
            "page_count": 1,
            "text": "Placeholder CV: dense electrode arrays.",
        },
    ],
    "expected": [
        {"openalex_id": "https://openalex.org/a2", "note": "the example"},
        "A9",
    ],
}


@override_settings(**MODEL_SETTINGS)
class RecruitingRecallEvalTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="eval@researchhub_test.com",
            password="password",
            email="eval@researchhub_test.com",
            is_staff=True,
        )

    def _evaluate(self, turns):
        evaluator = RecruitingRecallEval(
            provider=FakeProvider(turns),
            oa_client=_openalex(),
            web_search_client=Mock(configured=False),
        )
        return evaluator.run(RecallCase.from_dict(CASE), self.user)

    def test_reports_where_each_expected_person_showed_up(self):
        # Arrange
        turns = [
            tool_turn("t1", "find_people", {"description": "spike sorting"}),
            tool_turn(
                "t2",
                SET_LIST,
                {
                    "brief": "Spike sorting.",
                    "people": [
                        {"openalex_id": "A1", "reason": "Leads it."},
                        {"openalex_id": "A2", "reason": "Arrays."},
                    ],
                },
            ),
            text_turn("Searched spike sorting."),
        ]

        # Act
        result = self._evaluate(turns)

        # Assert
        self.assertEqual(result.status, AgentExecution.Status.SUCCEEDED)
        self.assertEqual(len(result.searches), 1)
        self.assertEqual(result.searches[0].people, ["A1", "A2"])
        self.assertEqual(result.list_size, 2)
        found, missed = result.sightings
        self.assertEqual(
            (found.openalex_id, found.searches, found.list_rank), ("A2", [(1, 2)], 2)
        )
        self.assertEqual(
            (missed.openalex_id, missed.searches, missed.list_rank), ("A9", [], None)
        )
        self.assertEqual((result.found, result.listed), (1, 1))

    def test_sends_the_case_files_with_the_message_and_deletes_the_chat(self):
        # Act
        result = self._evaluate([text_turn("Nothing to search.")])

        # Assert
        conversation = AgentConversation.objects.get(id=result.conversation_id)
        self.assertTrue(conversation.is_removed)
        files = AgentFile.objects.filter(conversation=conversation).order_by("id")
        self.assertEqual(
            [(f.filename, f.status, f.message is not None) for f in files],
            [
                ("jd.txt", AgentFile.Status.READY, True),
                ("example-cv.pdf", AgentFile.Status.READY, True),
            ],
        )
        self.assertEqual(result.searches, [])
        self.assertEqual((result.found, result.listed), (0, 0))

    def test_a_case_must_expect_someone(self):
        # Act / Assert
        with self.assertRaises(ValueError):
            RecallCase.from_dict({**CASE, "expected": []})
