from decimal import Decimal

from django.db import connection
from django.test.utils import CaptureQueriesContext

from feed.models import FeedEntry
from topic_pool.models import PoolQuestion, QuestionReview, RoundMatch
from topic_pool.tests.helpers import TopicPoolTestCase
from user.tests.helpers import create_user

Status = PoolQuestion.Status


class TopicPoolReadTests(TopicPoolTestCase):
    def get_pool(self, user=None):
        return self.client_for(user).get("/api/topic_pool/healthspan/").json()

    def get_question(self, slug="sauna", user=None):
        return self.client_for(user).get(f"/api/pool_question/{slug}/")

    def test_round_total_is_commitments_and_gifts(self):
        # Arrange
        self.commit(600)
        giver = self.people(1)[0]
        self.give(self.pool.pot, giver, 50)

        # Act
        pool = self.get_pool(giver)

        # Assert
        self.assertEqual(pool["round"]["total_usd"], 650)
        self.assertEqual(pool["round"]["closes_on"], "2027-02-15")
        self.assertEqual(
            {source["kind"]: source["usd"] for source in pool["sources"]},
            {"RESEARCHHUB": 600, "GIFTS": 50},
        )
        self.assertEqual(pool["viewer"]["given_usd"], 50)

    def test_hidden_pool_is_for_moderators_only(self):
        # Arrange
        self.pool.is_public = False
        self.pool.save()
        self.make_question()

        # Act
        public = self.client_for().get("/api/topic_pool/").json()["results"]
        staff = self.client_for(self.moderator).get("/api/topic_pool/").json()
        question = self.get_question()

        # Assert
        self.assertEqual(public, [])
        self.assertEqual(len(staff["results"]), 1)
        self.assertEqual(question.status_code, 404)

    def test_question_awaiting_approval_is_seen_by_its_asker_only(self):
        # Arrange
        self.make_question(document_status="PENDING")

        # Act
        stranger = self.get_question()
        asker = self.get_question(user=self.asker)

        # Assert
        self.assertEqual(stranger.status_code, 404)
        self.assertEqual(self.get_pool()["questions"], [])
        self.assertTrue(asker.json()["awaiting_approval"])
        self.assertTrue(asker.json()["viewer"]["is_author"])

    def test_one_person_counts_once(self):
        # Arrange
        question = self.make_question()
        first, second = self.people(2)
        for usd in (10, 15):
            self.give(question.pot, first, usd)
        self.give(question.pot, second, 5)

        # Act
        data = self.get_question(user=first).json()

        # Assert
        self.assertEqual(data["backers"]["count"], 2)
        self.assertEqual(data["pledged_usd"], 30)
        self.assertEqual(data["viewer"]["pledged_usd"], 25)
        self.assertEqual([p["pledged_usd"] for p in data["backers"]["people"]], [25, 5])
        self.assertEqual(
            [p["is_viewer"] for p in data["backers"]["people"]], [True, False]
        )

    def test_suspended_and_spam_accounts_do_not_count(self):
        # Arrange
        question = self.make_question(status=Status.IN_ROUND)
        people = self.people(4)
        for user in people:
            self.give(question.pot, user, 10)
        people[0].is_suspended = True
        people[0].save()
        people[1].probable_spammer = True
        people[1].save()

        # Act
        data = self.get_question().json()

        # Assert
        self.assertEqual(data["backers"]["count"], 2)
        self.assertEqual(data["match_basis"]["counted_usd"], 20)
        self.assertEqual(data["pledged_usd"], 40)

    def test_estimate_favors_the_question_with_more_people(self):
        # Arrange
        self.commit(1000)
        self.pool.question_share_cap = Decimal(1)
        self.pool.save()
        many = self.make_question("sauna", Status.IN_ROUND)
        few = self.make_question("creatine", Status.IN_ROUND)
        people = self.people(12)
        for user in people[:10]:
            self.give(many.pot, user, 10)
        for user in people[10:]:
            self.give(few.pot, user, 50)

        # Act
        questions = {q["slug"]: q for q in self.get_pool()["questions"]}

        # Assert: 10 people give (10 x 3.162)^2 - 100 = 900, 2 give 100
        self.assertEqual(questions["sauna"]["match_usd"], 900)
        self.assertEqual(questions["creatine"]["match_usd"], 100)
        self.assertEqual(questions["sauna"]["match_share"], 0.9)
        self.assertAlmostEqual(
            questions["sauna"]["match_basis"]["others_weight"], 100, places=3
        )

    def test_question_outside_the_round_gets_no_estimate(self):
        # Arrange
        self.commit(1000)
        question = self.make_question()
        for user in self.people(3):
            self.give(question.pot, user, 10)

        # Act / Assert
        self.assertEqual(self.get_question().json()["match_usd"], 0)

    def test_paid_question_keeps_what_it_got(self):
        # Arrange
        self.commit(1000)
        question = self.make_question(status=Status.PAID)
        RoundMatch.objects.create(
            round=self.round,
            question=question,
            backers=10,
            share=Decimal("0.2"),
            amount_usd=Decimal(200),
            amount_rsc=Decimal(400),
        )

        # Act
        data = self.get_question().json()

        # Assert
        self.assertEqual(data["match_usd"], 200)
        self.assertEqual(data["match_share"], 0.2)
        self.assertEqual(data["pool"]["round_number"], 1)

    def test_shows_the_latest_verdict(self):
        # Arrange
        question = self.make_question()
        for verdict, note in (("NEEDS_REWORDING", "In whom?"), ("APPROVED", "Good.")):
            QuestionReview.objects.create(
                question=question, reviewer=self.moderator, verdict=verdict, note=note
            )

        # Act
        review = self.get_question().json()["review"]

        # Assert
        self.assertEqual((review["verdict"], review["note"]), ("APPROVED", "Good."))

    def test_share_text_says_how_many_more_backers_it_needs(self):
        # Arrange
        question = self.make_question()
        *people, last = self.people(10)

        # Act
        none = self.get_question().json()["share_text"]
        for user in people:
            self.give(question.pot, user, 5)
        nine = self.get_question().json()["share_text"]
        self.give(question.pot, last, 5)
        ten = self.get_question().json()["share_text"]

        # Assert
        self.assertIn("If 10 more people back it", none)
        self.assertIn("If 1 more person backs it", nine)
        self.assertIn("The more people back this question", ten)

    def test_backers_endpoint_lists_everyone(self):
        # Arrange
        question = self.make_question()
        for user in self.people(15):
            self.give(question.pot, user, 5)

        # Act
        shown = self.get_question().json()["backers"]["people"]
        everyone = self.client_for().get("/api/pool_question/sauna/backers/").json()

        # Assert
        self.assertEqual(len(shown), 12)
        self.assertEqual(len(everyone["results"]), 15)

    def test_viewer_is_always_among_the_faces(self):
        # Arrange
        question = self.make_question()
        people = self.people(15)
        for user in people:
            self.give(question.pot, user, 5)

        # Act
        shown = self.get_question(user=people[-1]).json()["backers"]["people"]

        # Assert
        self.assertEqual(len(shown), 12)
        self.assertTrue(shown[0]["is_viewer"])

    def test_filters_questions_by_status(self):
        # Arrange
        self.make_question("sauna", Status.IN_REVIEW)
        self.make_question("creatine")

        # Act
        data = self.client_for().get("/api/pool_question/?status=IN_REVIEW").json()

        # Assert
        self.assertEqual([q["slug"] for q in data["results"]], ["sauna"])

    def test_queries_do_not_grow_with_questions_or_backers(self):
        # Arrange
        def fill(slugs, people):
            for slug in slugs:
                question = self.make_question(slug)
                QuestionReview.objects.create(
                    question=question,
                    reviewer=self.moderator,
                    verdict="APPROVED",
                    note="ok",
                )
                for user in people:
                    self.give(question.pot, user, 5)

        def count():
            with CaptureQueriesContext(
                connection,
            ) as queries:
                self.get_pool()
            return len(queries)

        people = self.people(6)
        fill(["one"], people[:2])
        count()  # Fills the content type cache.
        few = count()

        # Act
        fill(["two", "three", "four"], people)
        many = count()

        # Assert
        self.assertEqual(few, many)

    def test_questions_stay_out_of_the_feed_and_link_to_the_pool_pages(self):
        # Act
        with self.captureOnCommitCallbacks(execute=True):
            question = self.make_question()

        # Assert
        document = question.grant.unified_document
        self.assertFalse(FeedEntry.objects.filter(unified_document=document).exists())
        self.assertTrue(
            document.frontend_view_link().endswith("/pools/questions/sauna")
        )
        self.assertTrue(
            self.pool.grant.unified_document.frontend_view_link().endswith(
                "/pools/healthspan"
            )
        )

    def test_asker_does_not_own_the_money(self):
        # Act
        question = self.make_question()

        # Assert
        self.assertEqual(question.grant.created_by, self.bank)
        self.assertEqual(question.pot.created_by, self.bank)

    def test_anonymous_people_can_read(self):
        # Arrange
        self.make_question()
        create_user(email="someone@example.com")

        # Act / Assert
        self.assertEqual(self.client_for().get("/api/topic_pool/").status_code, 200)
        self.assertEqual(self.get_question().status_code, 200)
