"""The brief, the number wanted and the searches the agent leaves for refills."""

import json
from unittest.mock import Mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from research_ai.models import RecruitingList
from research_ai.prompts.recruiting_chat_prompts import (
    build_recruiting_chat_system_prompt,
)
from research_ai.services.notebook_chat.people_search_tools import (
    PeopleSearchToolset,
)
from research_ai.services.recruiting_chat.filters import FilterCheck, SearchFilters
from research_ai.services.recruiting_chat.list_service import (
    MAX_BRIEF_CHARS,
    UNREAD_CHANGE_ERROR,
    RecruitingListService,
)
from research_ai.services.recruiting_chat.list_tools import (
    BRIEF_REQUIRED_ERROR,
    READ_LIST,
    SET_LIST,
    RecruitingListToolset,
)
from research_ai.services.recruiting_chat.service import RecruitingChatService
from research_ai.tests.agent.persistence_test_helpers import (
    FakeProvider,
    text_turn,
    tool_turn,
)
from research_ai.tests.recruiting_chat.refill_helpers import (
    GERMANY,
    MODEL_SETTINGS,
    FakePeople,
)
from research_ai.tests.recruiting_chat.test_recruiting_list_filters import located

PEOPLE = [{"openalex_id": "A1", "reason": "Fits."}]


class BriefTestCase(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="recruiter@researchhub_test.com",
            email="recruiter@researchhub_test.com",
            is_staff=True,
        )
        self.conversation = RecruitingChatService().create_conversation(self.user)
        self.lists = RecruitingListService()
        self.lists.record_candidates(self.conversation, [located(1), located(2)])

    @property
    def list(self):
        return RecruitingList.objects.get(conversation=self.conversation)

    def type(self, text):
        return RecruitingChatService().engine.conversations.add_human_message(
            self.conversation, text
        )

    def set_list(self, **args):
        toolset = RecruitingListToolset(conversation=self.conversation)
        tools = {tool.name: tool for tool in toolset.build_tools()}
        tools[READ_LIST].handler({})
        return tools[SET_LIST].handler({"people": PEOPLE, **args})


class BriefTests(BriefTestCase):
    def test_set_list_saves_the_brief_and_the_number_wanted(self):
        # Arrange
        message = self.type("Forty protein chemists")

        # Act
        result = self.set_list(brief="  Protein chemists.\n", people_wanted=40)

        # Assert
        self.assertNotIn("error", result)
        self.assertEqual(self.list.brief, "Protein chemists.")
        self.assertEqual(self.list.people_wanted, 40)
        self.assertEqual(self.list.brief_sequence, message.sequence + 1)

    def test_set_list_without_a_brief_is_refused_and_changes_nothing(self):
        for brief in (None, "", "  \n", 7, ["x"], "\x00"):
            with self.subTest(brief=brief):
                # Act
                result = self.set_list(brief=brief)

                # Assert
                self.assertEqual(result, {"error": BRIEF_REQUIRED_ERROR})
                self.assertFalse(self.list_exists())

    def list_exists(self):
        return RecruitingList.objects.filter(
            conversation=self.conversation, version__gt=0
        ).exists()

    def test_the_brief_is_required_of_every_call_by_the_schema(self):
        # Act
        toolset = RecruitingListToolset(conversation=self.conversation)
        schema = toolset.build_tools()[0].input_schema

        # Assert
        self.assertEqual(schema["required"], ["people", "brief"])
        self.assertEqual(schema["properties"]["brief"]["maxLength"], MAX_BRIEF_CHARS)
        self.assertIn(
            "No personal characteristics", schema["properties"]["brief"]["description"]
        )

    def test_a_brief_too_long_is_cut_and_the_agent_told(self):
        # Act
        result = self.set_list(brief="x" * (MAX_BRIEF_CHARS + 1))

        # Assert
        self.assertEqual(len(self.list.brief), MAX_BRIEF_CHARS)
        self.assertIn("The brief was cut", result["notes"][0])

    def test_each_call_replaces_the_brief_even_one_that_changes_nobody(self):
        # Arrange
        self.set_list(brief="First.", people_wanted=40)

        # Act
        result = self.set_list(brief="Second.")

        # Assert
        self.assertFalse(result["changed"])
        self.assertEqual(self.list.brief, "Second.")
        self.assertEqual(self.list.people_wanted, 40)

    def test_the_number_wanted_is_kept_within_bounds_and_must_be_a_number(self):
        for given, saved in ((0, 1), (500, 100), (True, 100), ("40", 100)):
            with self.subTest(given=given):
                # Act
                self.set_list(brief="Any.", people_wanted=given)

                # Assert
                self.assertEqual(self.list.people_wanted, saved)

    def test_a_refused_set_list_saves_no_brief(self):
        # Arrange
        self.set_list(brief="First.")
        self.lists.replace_filters(self.conversation, GERMANY)
        toolset = RecruitingListToolset(conversation=self.conversation)
        set_list = {t.name: t for t in toolset.build_tools()}[SET_LIST]

        # Act
        result = set_list.handler({"people": PEOPLE, "brief": "Second."})

        # Assert
        self.assertEqual(result, {"error": UNREAD_CHANGE_ERROR})
        self.assertEqual(self.list.brief, "First.")

    def test_the_prompt_explains_the_brief(self):
        # Act
        prompt = build_recruiting_chat_system_prompt()

        # Assert
        self.assertIn("Every set_list call carries a brief", prompt)
        self.assertIn(f"in at most {MAX_BRIEF_CHARS}", prompt)
        self.assertNotIn("{{", prompt)


@override_settings(**MODEL_SETTINGS)
class SearchesTests(BriefTestCase):
    def run_turn(self, *turns, text="Hiring"):
        service = RecruitingChatService(
            provider=FakeProvider([*turns, text_turn("Done.")]),
            oa_client=FakePeople((1, "DE"), (2, "DE")),
            web_search_client=Mock(configured=False),
            screening_service=Mock(rejects=Mock(return_value=False)),
        )
        execution = service.submit_message(self.conversation, text)
        service.run_turn(execution.id)

    @staticmethod
    def find(name, **args):
        return tool_turn(name, "find_people", {"description": name, **args})

    def test_the_latest_turn_that_searched_leaves_its_searches(self):
        # Arrange: the last turn searches nothing.
        self.run_turn(self.find("first"))
        self.run_turn(
            self.find("second", keywords="a b", year_from=2020, max_people=40),
            self.find("third", extra="ignored"),
        )

        # Act
        self.run_turn(tool_turn("t1", READ_LIST, {}))

        # Assert
        self.assertEqual(
            self.list.searches,
            [
                {
                    "description": "second",
                    "keywords": "a b",
                    "year_from": 2020,
                    "max_people": 40,
                },
                {"description": "third", "max_people": 25},
            ],
        )

    def test_at_most_three_are_kept_and_none_twice(self):
        # Act
        self.run_turn(*(self.find(name) for name in ("a", "a", "b", "c", "d")))

        # Assert: the toolset itself refuses a fourth call.
        self.assertEqual([s["description"] for s in self.list.searches], ["a", "b"])

    def test_a_search_that_did_not_go_through_is_not_kept(self):
        # Arrange
        kept = []
        failing = PeopleSearchToolset(
            oa_client=FakePeople(fail=True), search_sink=kept.append
        )
        empty = PeopleSearchToolset(oa_client=FakePeople(), search_sink=kept.append)

        # Act
        failed = failing.find_people({"description": "spike sorting"})
        refused = empty.find_people({"description": " "})

        # Assert
        self.assertIn("error", failed)
        self.assertIn("error", refused)
        self.assertEqual(kept, [])

    def test_a_search_that_cannot_be_kept_still_returns_its_people(self):
        # Arrange
        toolset = PeopleSearchToolset(
            oa_client=FakePeople((1, "DE")), search_sink=Mock(side_effect=OSError)
        )

        # Act
        result = toolset.find_people({"description": "spike sorting"})

        # Assert
        self.assertEqual([p["openalex_id"] for p in result["people"]], ["A1"])

    def test_only_a_filtered_search_that_came_up_short_counts_whom_it_lost(self):
        # Arrange: one of the two people passes.
        client = FakePeople((1, "DE"), (2, "US"))
        check = FilterCheck(GERMANY)
        cases = ((2, check, {"countries": 1}), (1, check, {}), (25, None, {}))
        for wanted, people_filter, expected in cases:
            with self.subTest(wanted=wanted):
                toolset = PeopleSearchToolset(
                    oa_client=client, people_filter=lambda f=people_filter: f
                )

                # Act
                toolset.find_people({"description": "x", "max_people": wanted})

                # Assert
                self.assertEqual(dict(toolset.shortfall), expected)

    def test_brief_and_searches_are_in_no_api_response(self):
        # Arrange
        self.set_list(brief="SECRET protein chemists", people_wanted=4)
        self.lists.save_searches(self.conversation, [{"description": "SECRET search"}])
        self.run_turn(
            tool_turn(
                "t1",
                SET_LIST,
                {"people": PEOPLE, "brief": "SECRET again", "people_wanted": 4},
            )
        )
        service = RecruitingChatService()

        # Act
        shown = json.dumps(
            [
                service.get_list(self.conversation),
                service.representation(self.conversation),
                service.list_conversations(self.user),
                service.export_csv(self.conversation),
                self.lists.person(self.conversation, "A1"),
            ],
            default=str,
        )

        # Assert
        self.assertNotIn("SECRET", shown)
        for key in ('"brief"', "searches", "people_wanted", "refilled"):
            self.assertNotIn(key, shown)

    @override_settings(RESEARCH_AI_RECRUITING_REFILL_JOB="off")
    def test_they_are_saved_with_the_setting_off(self):
        # Act
        self.run_turn(
            self.find("first"),
            tool_turn("t1", SET_LIST, {"people": PEOPLE, "brief": "Chemists."}),
        )

        # Assert
        self.assertEqual(self.list.brief, "Chemists.")
        self.assertEqual(
            self.list.searches, [{"description": "first", "max_people": 25}]
        )


class NarrowingTests(TestCase):
    def test_narrows(self):
        include = (("I1", "Example University"), ("I2", "Example Institute"))
        cases = (
            ({"countries": ("DE",)}, {}, True),
            ({}, {"countries": ("DE",)}, False),
            ({"countries": ("DE",)}, {"countries": ("US", "DE")}, True),
            ({"countries": ("DE", "FR")}, {"countries": ("DE", "US")}, False),
            ({"countries": ("US", "DE")}, {"countries": ("DE", "US")}, True),
            ({"sectors": ("industry",)}, {"sectors": ("academia",)}, False),
            (
                {"institutions_include": include[:1]},
                {"institutions_include": include},
                True,
            ),
            (
                {"institutions_include": include},
                {"institutions_include": include[:1]},
                False,
            ),
            (
                {"institutions_exclude": include},
                {"institutions_exclude": include[:1]},
                True,
            ),
            ({}, {"institutions_exclude": include}, False),
            ({"published_within_years": 1}, {"published_within_years": 5}, True),
            ({"published_within_years": 5}, {"published_within_years": 1}, False),
            ({}, {"published_within_years": 1}, False),
            ({"experience": ("0-5",)}, {"experience": ("0-5", "6-10")}, True),
            ({"experience": ("16+",)}, {"experience": ("0-5",)}, False),
            # Narrower in one filter, wider in another.
            ({"countries": ("DE",)}, {"sectors": ("industry",)}, False),
        )
        for new, old, expected in cases:
            with self.subTest(new=new, old=old):
                # Act
                narrows = SearchFilters(**new).narrows(SearchFilters(**old))

                # Assert
                self.assertEqual(narrows, expected)

    def test_rules_ignore_order_and_names(self):
        # Arrange
        one = SearchFilters(
            countries=("DE", "US"), institutions_include=(("I1", "Old name"),)
        )
        other = SearchFilters(
            countries=("US", "DE"), institutions_include=(("I1", "New name"),)
        )

        # Act / Assert
        self.assertEqual(one.rules(), other.rules())
        self.assertNotEqual(one.rules(), GERMANY.rules())
