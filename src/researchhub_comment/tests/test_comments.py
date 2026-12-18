import threading
import time
from unittest.mock import Mock, patch

from django.contrib.contenttypes.models import ContentType
from django.db import connection, transaction
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase

from mailing_list.services import EmailService
from notification.services import NotificationService
from paper.tests.helpers import add_to_journal, create_paper
from purchase.models import Balance
from reputation.distributions import Distribution as Dist
from reputation.distributor import Distributor
from reputation.models import Bounty, BountyFee
from reputation.views.bounty_view import _create_bounty_checks
from researchhub_access_group.constants import ADMIN
from researchhub_access_group.models import Permission
from researchhub_comment.constants.rh_comment_thread_types import (
    COMMUNITY_REVIEW,
    GENERIC_COMMENT,
    PEER_REVIEW,
)
from researchhub_comment.events import comment_submitted
from researchhub_comment.models import RhCommentModel
from researchhub_comment.services.comment_notification_service import (
    notify_mentioned_users,
)
from researchhub_comment.tasks import celery_create_mention_notification
from researchhub_comment.tests.helpers import create_rh_comment
from review.models import Review
from user.constants.risk_score_constants import TRUSTED_THRESHOLD
from user.models import RiskScore, User
from user.related_models.user_model import FOUNDATION_EMAIL
from user.tests.helpers import (
    create_moderator,
    create_random_default_user,
    create_user,
    make_user_verified,
)


class CommentBountyBalanceConcurrencyTests(APITransactionTestCase):
    def setUp(self):
        self.bank_user = create_user(email="bank@researchhub.com")
        self.foundation = create_user(email=FOUNDATION_EMAIL)
        self.paper_uploader = create_random_default_user("bounty_race_uploader")
        self.paper = add_to_journal(create_paper(uploaded_by=self.paper_uploader))
        self.paper_content_type = ContentType.objects.get_for_model(self.paper)
        BountyFee.objects.create(rh_pct=0.07, dao_pct=0.02)
        Balance.objects.create(
            user=self.foundation,
            content_type=self.paper_content_type,
            object_id=self.paper.id,
            amount="109",
        )

    def test_balance_is_rechecked_after_waiting_for_user_lock(self):
        # Arrange
        request_at_debit_boundary = threading.Event()
        responses = []
        errors = []
        select_for_update = User.objects.select_for_update

        def checked_bounty_balance(*args, **kwargs):
            result = _create_bounty_checks(*args, **kwargs)
            request_at_debit_boundary.set()
            return result

        def select_user_for_update(*args, **kwargs):
            request_at_debit_boundary.set()
            return select_for_update(*args, **kwargs)

        def create_comment_bounty():
            try:
                client = APIClient()
                client.force_authenticate(self.foundation)
                responses.append(
                    client.post(
                        f"/api/paper/{self.paper.id}/comments/"
                        "create_comment_with_bounty/",
                        {
                            "comment_content_json": {
                                "ops": [{"insert": "Concurrent bounty"}]
                            },
                            "amount": "100",
                        },
                        format="json",
                    )
                )
            except Exception as error:
                errors.append(error)
            finally:
                connection.close()

        request_thread = threading.Thread(target=create_comment_bounty)

        # Act: hold the user lock while the request starts, consume the
        # available balance, then let the request acquire the lock and recheck.
        with transaction.atomic():
            User.objects.select_for_update().get(pk=self.foundation.pk)
            with (
                patch.object(
                    User.objects,
                    "select_for_update",
                    side_effect=select_user_for_update,
                ),
                patch(
                    "researchhub_comment.views.rh_comment_view._create_bounty_checks",
                    side_effect=checked_bounty_balance,
                ),
            ):
                request_thread.start()
                self.assertTrue(request_at_debit_boundary.wait(timeout=5))
                Balance.objects.create(
                    user=self.foundation,
                    content_type=self.paper_content_type,
                    object_id=self.paper.id,
                    amount="-109",
                )

        request_thread.join(timeout=5)

        # Assert
        self.assertFalse(request_thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0].status_code, 402)
        self.assertEqual(self.foundation.get_available_balance(), 0)
        self.assertFalse(Bounty.objects.exists())
        self.assertFalse(RhCommentModel.objects.exists())


class CommentViewTests(APITestCase):
    def setUp(self):
        self.bank_user = create_user(email="bank@researchhub.com")
        self.paper_uploader = create_random_default_user("paper_uploader_1")
        self.user_1 = create_random_default_user("comment_user_1")
        self.user_2 = create_random_default_user("comment_user_2")
        self.user_3 = create_random_default_user("comment_user_3")
        self.user_4 = create_random_default_user("comment_user_4")
        self.moderator = create_moderator(first_name="moderator", last_name="moderator")
        self.foundation = create_user(email=FOUNDATION_EMAIL)
        BountyFee.objects.create(rh_pct=0.07, dao_pct=0.02)
        self.paper = add_to_journal(create_paper(uploaded_by=self.paper_uploader))
        self.verified_user = create_random_default_user("verified_user")
        make_user_verified(self.verified_user)

    def _create_comment(self, obj_name, obj_id, created_by, data):
        self.client.force_authenticate(created_by)
        res = self.client.post(
            f"/api/{obj_name}/{obj_id}/comments/create_rh_comment/", {**data}
        )
        return res

    def _give_rsc(self, user, amount):
        distribution = Dist("REWARD", amount, give_rep=False)
        distributor = Distributor(distribution, user, user, time.time(), user)
        distributor.distribute()

    def _create_comment_bounty(self, obj_name, obj_id, created_by, data):
        self.client.force_authenticate(created_by)
        res = self.client.post(
            f"/api/{obj_name}/{obj_id}/comments/create_comment_with_bounty/", {**data}
        )
        return res

    def _create_paper_comment(
        self, paper_id, created_by, text="this is a test comment", **kwargs
    ):
        res = self._create_comment(
            "paper",
            paper_id,
            created_by,
            {
                "comment_content_json": {"ops": [{"insert": text}]},
                **kwargs,
            },
        )
        return res

    def _create_paper_comment_with_bounty(
        self, paper_id, created_by, text="this is a test comment", amount=100, **kwargs
    ):

        res = self._create_comment_bounty(
            "paper",
            paper_id,
            created_by,
            {
                "comment_content_json": {"ops": [{"insert": text}]},
                "amount": amount,
                **kwargs,
            },
        )
        return res

    def _create_review_comment(self, paper_id, created_by, **kwargs):
        return self._create_paper_comment(
            paper_id, created_by, thread_type="REVIEW", comment_type="REVIEW", **kwargs
        )

    def test_comment_creator_can_edit(self):
        creator = self.user_1
        comment = self._create_paper_comment(self.paper.id, creator)
        self.client.force_authenticate(self.user_1)

        res = self.client.patch(
            f"/api/paper/{self.paper.id}/comments/{comment.data['id']}/",
            {
                "comment_content_json": {
                    "ops": [{"insert": "this is an updated test comment"}]
                },
            },
        )

        self.assertEqual(res.status_code, 200)

    def test_publishes_comment_submitted_on_post_and_edit(self) -> None:
        """Posting a comment and editing it each announce the comment once."""
        # Arrange
        receiver = Mock()
        comment_submitted.connect(
            receiver, dispatch_uid="test_comment_submitted_event", weak=False
        )

        # Act
        try:
            with self.captureOnCommitCallbacks(execute=True):
                comment = self._create_paper_comment(self.paper.id, self.user_1)
            with self.captureOnCommitCallbacks(execute=True):
                self.client.patch(
                    f"/api/paper/{self.paper.id}/comments/{comment.data['id']}/",
                    {"comment_content_json": {"ops": [{"insert": "an edit"}]}},
                )
        finally:
            comment_submitted.disconnect(dispatch_uid="test_comment_submitted_event")

        # Assert
        comment_ids = [
            call.kwargs["event"].comment_id for call in receiver.call_args_list
        ]
        self.assertEqual(comment_ids, [comment.data["id"], comment.data["id"]])

    def test_comment_author_can_post_author_update(self):
        # Arrange
        author = self.paper.uploaded_by
        self.client.force_authenticate(author)

        # Act
        res = self.client.post(
            f"/api/paper/{self.paper.id}/comments/create_rh_comment/",
            {
                "comment_content_json": {
                    "ops": [{"insert": "this is an author update"}]
                },
                "thread_type": "AUTHOR_UPDATE",
            },
        )

        # Assert
        self.assertEqual(res.status_code, 200)

    def test_comment_non_author_cant_post_author_update(self):
        # Arrange
        non_author = self.user_1
        self.client.force_authenticate(non_author)

        # Act
        res = self.client.post(
            f"/api/paper/{self.paper.id}/comments/create_rh_comment/",
            {
                "comment_content_json": {
                    "ops": [{"insert": "this is an author update"}]
                },
                "thread_type": "AUTHOR_UPDATE",
            },
        )

        # Assert
        self.assertEqual(res.status_code, 403)

    def test_non_comment_creator_cant_edit(self):
        creator = self.user_1
        comment = self._create_paper_comment(self.paper.id, creator)
        self.client.force_authenticate(self.user_2)

        update_comment_res = self.client.patch(
            f"/api/paper/{self.paper.id}/comments/{comment.data['id']}/",
            {
                "comment_content_json": {
                    "ops": [{"insert": "this is a failed updated test comment"}]
                },
            },
        )

        self.assertEqual(update_comment_res.status_code, 403)

    def test_nested_discussion_counts(self):
        creator_1 = self.user_1
        creator_2 = self.user_2
        creator_3 = self.user_3
        parent_comment_1 = self._create_paper_comment(self.paper.id, creator_1)
        parent_comment_2 = self._create_paper_comment(self.paper.id, creator_2)
        comment_1 = self._create_paper_comment(
            self.paper.id, creator_3, parent_id=parent_comment_1.data["id"]
        )
        comment_2 = self._create_paper_comment(
            self.paper.id, creator_3, parent_id=parent_comment_2.data["id"]
        )
        comment_3 = self._create_paper_comment(
            self.paper.id, creator_3, parent_id=comment_2.data["id"]
        )
        comment_4 = self._create_paper_comment(
            self.paper.id, creator_3, parent_id=comment_3.data["id"]
        )
        comment_5 = self._create_paper_comment(
            self.paper.id, creator_1, parent_id=comment_4.data["id"]
        )
        comment_6 = self._create_paper_comment(
            self.paper.id, creator_2, parent_id=comment_5.data["id"]
        )

        res = self.client.get(f"/api/paper/{self.paper.id}/")

        self.assertEqual(comment_1.status_code, 200)
        self.assertEqual(comment_6.status_code, 200)
        self.assertEqual(res.data["discussion_count"], 8)

    def test_filter_by_reviews(self):
        review_creator = self.user_1
        regular_creator = self.user_2
        self._create_paper_comment(
            self.paper.id, review_creator, thread_type="REVIEW", comment_type="REVIEW"
        )
        self._create_paper_comment(self.paper.id, regular_creator)

        peer_review_res = self.client.get(  # noqa: E501
            f"/api/paper/{self.paper.id}/comments/?filtering=REVIEW&ordering=BEST&ascending=FALSE"
        )
        regular_res = self.client.get(
            f"/api/paper/{self.paper.id}/comments/?ordering=BEST&ascending=FALSE"
        )

        self.assertEqual(peer_review_res.status_code, 200)
        self.assertEqual(peer_review_res.data["count"], 1)
        self.assertEqual(regular_res.status_code, 200)
        self.assertEqual(regular_res.data["count"], 1)

    def test_filter_by_bounties(self):
        bounty_creator = self.foundation
        regular_creator = self.user_2
        review_creator = self.user_3
        distribution = Dist("REWARD", 1000000000, give_rep=False)

        distributor = Distributor(
            distribution, bounty_creator, bounty_creator, time.time(), bounty_creator
        )
        distributor.distribute()
        comment_1 = self._create_paper_comment_with_bounty(
            self.paper.id, bounty_creator
        )
        comment_2 = self._create_paper_comment_with_bounty(
            self.paper.id, bounty_creator
        )
        self.assertEqual(comment_1.status_code, 201)
        self.assertEqual(comment_2.status_code, 201)
        _ = self._create_paper_comment(self.paper.id, regular_creator)
        self._create_paper_comment(self.paper.id, review_creator, thread_type="REVIEW")

        bounty_res = self.client.get(  # noqa: E501
            f"/api/paper/{self.paper.id}/comments/?filtering=BOUNTY&ordering=BEST&ascending=FALSE"
        )
        regular_res = self.client.get(
            f"/api/paper/{self.paper.id}/comments/?ordering=BEST&ascending=FALSE"
        )

        self.assertEqual(bounty_res.status_code, 200)
        self.assertEqual(bounty_res.data["count"], 2)
        self.assertEqual(regular_res.status_code, 200)
        self.assertEqual(regular_res.data["count"], 1)

    def test_notifies_mentioned_users(self) -> None:
        """Valid mentions send one inbox notice and one email after commit."""
        # Arrange
        creator = self.user_1
        recipient = self.user_2

        # Act
        with (
            patch.object(NotificationService, "_send_notification"),
            patch.object(EmailService, "send_message_email") as send_email,
            self.captureOnCommitCallbacks(execute=True),
        ):
            comment = self._create_paper_comment(
                self.paper.id, creator, mentions=["", recipient.id]
            )
            celery_create_mention_notification(comment.data["id"], [recipient.id])
            send_email.assert_not_called()
        self.client.force_authenticate(recipient)

        notification_res = self.client.get("/api/notification/")

        # Assert
        self.assertEqual(notification_res.status_code, 200)
        self.assertEqual(notification_res.data["count"], 1)
        send_email.assert_called_once()
        recipients, subject, message = send_email.call_args.args
        self.assertEqual(recipients, [recipient.email])
        self.assertEqual(subject, f"{creator.full_name()} mentioned you in a comment")
        self.assertIn(
            '<div class="activity-comment"><p>this is a test comment</p></div>', message
        )
        self.assertEqual(
            send_email.call_args.kwargs,
            {
                "link": (
                    f"{self.paper.unified_document.frontend_view_link()}"
                    f"/conversation#comment-{comment.data['id']}"
                ),
                "is_html": True,
            },
        )

    def test_omits_private_comment_text_from_mention_email(self) -> None:
        """Mentions in a private thread email the card without the comment text."""
        # Arrange
        comment_id = self._create_paper_comment(self.paper.id, self.user_1).data["id"]
        Permission.objects.create(
            access_type=ADMIN,
            source=RhCommentModel.objects.get(id=comment_id).thread,
            user=self.user_1,
        )

        # Act
        with (
            patch.object(NotificationService, "_send_notification"),
            patch.object(EmailService, "send_message_email") as send_email,
            self.captureOnCommitCallbacks(execute=True),
        ):
            notify_mentioned_users(comment_id, [self.user_2.id])

        # Assert
        send_email.assert_called_once()
        self.assertNotIn("this is a test comment", send_email.call_args.args[2])

    def test_list_counts_the_replies_hidden_below_the_fifth_level(self) -> None:
        """A level-5 reply nests none of its replies and counts all of them."""
        # Arrange
        chain = [create_rh_comment(paper=self.paper, created_by=self.user_1)]
        for _ in range(7):
            chain.append(
                create_rh_comment(
                    paper=self.paper, created_by=self.user_1, parent=chain[-1]
                )
            )

        # Act
        res = self.client.get(f"/api/paper/{self.paper.id}/comments/")

        # Assert
        level_five_reply = res.data["results"][0]
        for _ in range(5):
            level_five_reply = level_five_reply["children"][0]
        self.assertEqual(level_five_reply["children"], [])
        self.assertEqual(level_five_reply["hidden_replies_count"], 2)

    def test_get_frontend_view_link_opens_the_tab_of_the_root_comment(self) -> None:
        """Replies under reviews open the reviews tab and others the conversation."""
        # Arrange
        root_comment = create_rh_comment(paper=self.paper, created_by=self.user_1)
        reply = create_rh_comment(
            paper=self.paper, created_by=self.user_1, parent=root_comment
        )
        base_url = self.paper.unified_document.frontend_view_link()
        expected_tabs = {
            GENERIC_COMMENT: "conversation",
            COMMUNITY_REVIEW: "reviews",
            PEER_REVIEW: "reviews",
        }

        for comment_type, tab in expected_tabs.items():
            with self.subTest(comment_type=comment_type):
                root_comment.comment_type = comment_type

                # Act
                link = reply.get_frontend_view_link()

                # Assert
                self.assertEqual(link, f"{base_url}/{tab}#comment-{reply.id}")

    def test_censored_top_level_comments_excluded_from_list(self):
        """
        Test that censored top-level comments are completely excluded
        from the list endpoint.
        """
        parent_comment = self._create_paper_comment(self.paper.id, self.user_1)
        self._create_paper_comment(
            self.paper.id, self.user_2, parent_id=parent_comment.data["id"]
        )
        self._create_paper_comment(
            self.paper.id, self.user_3, parent_id=parent_comment.data["id"]
        )

        # Verify the top-level comment is initially visible in the list
        comments_res = self.client.get(f"/api/paper/{self.paper.id}/comments/")
        self.assertEqual(comments_res.status_code, 200)
        self.assertEqual(comments_res.data["count"], 1)

        # Censor the parent comment
        self.client.force_authenticate(self.moderator)
        censor_res = self.client.delete(
            f"/api/paper/{self.paper.id}/comments/{parent_comment.data['id']}/censor/"
        )
        self.assertEqual(censor_res.status_code, 200)

        # Get comments list again - censored comment should be gone
        comments_res = self.client.get(f"/api/paper/{self.paper.id}/comments/")
        self.assertEqual(comments_res.status_code, 200)
        self.assertEqual(comments_res.data["count"], 0)
        self.assertEqual(len(comments_res.data["results"]), 0)

    @patch("feed.activity_feed_cache.queue_activity_feed_cache_warm")
    def test_censor_warms_activity_feed_cache(self, mock_warm):
        # Arrange
        comment = self._create_paper_comment(self.paper.id, self.user_1)
        self.client.force_authenticate(self.moderator)

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.delete(
                f"/api/paper/{self.paper.id}/comments/{comment.data['id']}/censor/"
            )

        # Assert
        self.assertEqual(response.status_code, 200)
        mock_warm.assert_called_once()

    def test_censored_nested_comments_excluded_from_children(self):
        """
        Test that censored nested comments are excluded from the parent's
        children in list and detail views.
        """
        parent = self._create_paper_comment(self.paper.id, self.user_1)
        middle = self._create_paper_comment(
            self.paper.id, self.user_2, parent_id=parent.data["id"]
        )
        self._create_paper_comment(
            self.paper.id, self.user_3, parent_id=middle.data["id"]
        )

        # Verify initial state
        comments_res = self.client.get(f"/api/paper/{self.paper.id}/comments/")
        self.assertEqual(comments_res.status_code, 200)
        self.assertEqual(comments_res.data["count"], 1)

        # Censor the middle comment
        self.client.force_authenticate(self.moderator)
        censor_res = self.client.delete(
            f"/api/paper/{self.paper.id}/comments/{middle.data['id']}/censor/"
        )
        self.assertEqual(censor_res.status_code, 200)

        # Parent should still be visible, but the censored middle child excluded
        comments_res = self.client.get(f"/api/paper/{self.paper.id}/comments/")
        self.assertEqual(comments_res.data["count"], 1)
        top_comment = comments_res.data["results"][0]
        self.assertEqual(top_comment["id"], parent.data["id"])

        # The censored middle comment should not appear in parent's children
        child_ids = [c["id"] for c in top_comment["children"]]
        self.assertNotIn(middle.data["id"], child_ids)

        # Directly requesting the censored comment should return 404
        comment_detail_res = self.client.get(
            f"/api/paper/{self.paper.id}/comments/{middle.data['id']}/"
        )
        self.assertEqual(comment_detail_res.status_code, 404)

    def test_nested_censored_comments_excluded_from_hierarchy(self):
        """
        Test that censored comments are excluded from the comment hierarchy.
        """
        parent = self._create_paper_comment(self.paper.id, self.user_1)
        child1 = self._create_paper_comment(
            self.paper.id, self.user_2, parent_id=parent.data["id"]
        )
        self._create_paper_comment(
            self.paper.id, self.user_3, parent_id=child1.data["id"]
        )

        # Censor the middle comment
        self.client.force_authenticate(self.moderator)
        censor_res = self.client.delete(
            f"/api/paper/{self.paper.id}/comments/{child1.data['id']}/censor/"
        )
        self.assertEqual(censor_res.status_code, 200)

        # Get the top-level comment - censored child should be excluded
        comment_detail_res = self.client.get(
            f"/api/paper/{self.paper.id}/comments/{parent.data['id']}/"
        )
        self.assertEqual(comment_detail_res.status_code, 200)
        top_comment = comment_detail_res.data

        # The censored child should not appear in parent's children
        child_ids = [c["id"] for c in top_comment["children"]]
        self.assertNotIn(child1.data["id"], child_ids)

        # Now censor the parent too
        censor_res = self.client.delete(
            f"/api/paper/{self.paper.id}/comments/{parent.data['id']}/censor/"
        )
        self.assertEqual(censor_res.status_code, 200)

        # The list should now be empty since the top-level parent is removed
        comments_res = self.client.get(f"/api/paper/{self.paper.id}/comments/")
        self.assertEqual(comments_res.status_code, 200)
        self.assertEqual(comments_res.data["count"], 0)
        self.assertEqual(len(comments_res.data["results"]), 0)

    def test_censor_parent_cascades_to_descendants(self):
        """Censoring a parent soft-deletes all descendants and updates the
        discussion count to reflect that none of them are visible."""
        parent = self._create_paper_comment(self.paper.id, self.user_1)
        child = self._create_paper_comment(
            self.paper.id, self.user_2, parent_id=parent.data["id"]
        )
        self._create_paper_comment(
            self.paper.id, self.user_3, parent_id=child.data["id"]
        )

        # Arrange -- verify baseline: 1 top-level thread, 3 total comments
        paper_res = self.client.get(f"/api/paper/{self.paper.id}/")
        self.assertEqual(paper_res.data["discussion_count"], 3)

        # Act -- censor only the parent
        self.client.force_authenticate(self.moderator)
        censor_res = self.client.delete(
            f"/api/paper/{self.paper.id}/comments/{parent.data['id']}/censor/"
        )
        self.assertEqual(censor_res.status_code, 200)

        # Assert -- all 3 comments removed, count drops to 0
        paper_res = self.client.get(f"/api/paper/{self.paper.id}/")
        self.assertEqual(paper_res.data["discussion_count"], 0)

        comments_res = self.client.get(f"/api/paper/{self.paper.id}/comments/")
        self.assertEqual(comments_res.data["count"], 0)

    def test_censor_comment_with_bounty_cancels_bounty(self):
        """Censoring a comment cancels its attached bounties."""
        from reputation.models import Bounty

        self._give_rsc(self.foundation, 1_000_000)
        comment = self._create_paper_comment_with_bounty(
            self.paper.id, self.foundation, amount=100
        )
        self.assertEqual(comment.status_code, 201)

        bounty = Bounty.objects.filter(
            item_content_type__model="rhcommentmodel",
            item_object_id=comment.data["id"],
        ).first()
        self.assertEqual(bounty.status, Bounty.OPEN)

        # Act
        self.client.force_authenticate(self.moderator)
        censor_res = self.client.delete(
            f"/api/paper/{self.paper.id}/comments/{comment.data['id']}/censor/"
        )
        self.assertEqual(censor_res.status_code, 200)

        # Assert
        bounty.refresh_from_db()
        self.assertEqual(bounty.status, Bounty.CANCELLED)

    # ------------------------------------------------------------------
    #  DOCUMENT-METADATA METRICS TESTS
    # ------------------------------------------------------------------

    def _get_metadata(self):
        """Helper to fetch the document-metadata payload for ``self.paper``."""
        url = (
            f"/api/researchhub_unified_document/{self.paper.unified_document.id}"
            "/get_document_metadata/"
        )
        return self.client.get(url)

    def test_get_document_metadata_review_metrics_update(self):
        """
        Creating an assessed *peer-review* and then deleting it should
        respectively increase and decrease the ``reviews.count`` field
        returned by the ``get_document_metadata`` endpoint.
        """
        from review.models import Review

        # Authenticate as user_1 who will author the review comment & review
        self.client.force_authenticate(self.user_1)

        # 1) Baseline – there should be *no* reviews initially
        baseline_meta = self._get_metadata()
        self.assertEqual(baseline_meta.status_code, 200)
        baseline_review_count = baseline_meta.data["reviews"]["count"]
        self.assertEqual(baseline_review_count, 0)

        # 2) Create a *peer-review* RhComment **and** a corresponding Review
        # ----------------------------------------------------------------
        #   a) Create the peer-review comment itself
        comment_res = self._create_paper_comment(
            self.paper.id,
            self.user_1,
            thread_type="REVIEW",
            comment_type="REVIEW",
        )
        self.assertEqual(comment_res.status_code, 200)
        comment_id = comment_res.data["id"]

        #   b) Create a Review object that references this comment
        review_create_res = self.client.post(
            f"/api/researchhub_unified_document/{self.paper.unified_document.id}/review/",
            {
                "score": 8,
                "content_type": "rhcommentmodel",
                "object_id": comment_id,
            },
        )
        self.assertIn(review_create_res.status_code, (200, 201))

        # Mark the review as assessed so it counts toward review_metrics
        Review.objects.filter(id=review_create_res.data["id"]).update(is_assessed=True)

        # 3) Metadata should now report *one* review
        after_create_meta = self._get_metadata()
        self.assertEqual(after_create_meta.status_code, 200)
        self.assertEqual(
            after_create_meta.data["reviews"]["count"], baseline_review_count + 1
        )

        # 4) Delete the review (soft-delete)
        review_id = review_create_res.data["id"]
        review_delete_res = self.client.delete(
            f"/api/researchhub_unified_document/{self.paper.unified_document.id}/review/{review_id}/"
        )
        self.assertIn(review_delete_res.status_code, (200, 204))

        # 5) Metadata should revert back to the baseline count
        after_delete_meta = self._get_metadata()
        self.assertEqual(
            after_delete_meta.data["reviews"]["count"], baseline_review_count
        )

    def test_get_document_metadata_discussion_count_update(self):
        """
        Creating a *generic* comment should increase the `discussion_count`
        inside the document-metadata payload. Deleting that comment should
        bring the count back down.
        """

        self.client.force_authenticate(self.user_1)

        # Helper to pull discussion_count from metadata
        def _discussion_count():
            meta = self._get_metadata()
            self.assertEqual(meta.status_code, 200)
            documents_field = meta.data["documents"]
            # For papers, `documents` is a dict; for posts it may be a list.
            if isinstance(documents_field, list):
                doc_payload = documents_field[0]
            else:
                doc_payload = documents_field
            return doc_payload["discussion_aggregates"]["discussion_count"]

        baseline_discussion_ct = _discussion_count()

        # Create a *generic* top-level comment (counts toward discussion_count)
        comment_res = self._create_paper_comment(self.paper.id, self.user_1)
        self.assertEqual(comment_res.status_code, 200)
        comment_id = comment_res.data["id"]

        # Confirm increment
        self.assertEqual(_discussion_count(), baseline_discussion_ct + 1)

        # Censor the comment (soft delete)
        censor_res = self.client.delete(
            f"/api/paper/{self.paper.id}/comments/{comment_id}/censor/"
        )
        # Using censor instead of destroy; expect success
        self.assertEqual(censor_res.status_code, 200)

        # Count should revert to baseline
        self.assertEqual(_discussion_count(), baseline_discussion_ct)

    def test_filter_by_author_update(self):
        author_update_creator = self.paper.uploaded_by
        regular_creator = self.user_2
        self._create_paper_comment(
            self.paper.id,
            created_by=author_update_creator,
            thread_type="AUTHOR_UPDATE",
            comment_type="AUTHOR_UPDATE",
        )
        self._create_paper_comment(self.paper.id, regular_creator)

        author_update_res = self.client.get(
            f"/api/paper/{self.paper.id}/comments/?filtering=AUTHOR_UPDATE&ordering=BEST&ascending=FALSE"
        )
        regular_res = self.client.get(
            f"/api/paper/{self.paper.id}/comments/?ordering=BEST&ascending=FALSE"
        )

        self.assertEqual(author_update_res.status_code, 200)
        self.assertEqual(author_update_res.data["count"], 1)
        self.assertEqual(regular_res.status_code, 200)
        self.assertEqual(regular_res.data["count"], 1)

    def test_best_ordering_verified_user_ranks_above_unverified(self):
        """Verified user's comment should sort above an unverified user's
        comment even when the unverified comment has a higher raw score."""
        # Arrange
        verified = self._create_paper_comment(self.paper.id, self.verified_user)
        unverified = self._create_paper_comment(self.paper.id, self.user_1)
        RhCommentModel.objects.filter(id=unverified.data["id"]).update(score=2)

        # Act
        self.client.force_authenticate(self.user_1)
        res = self.client.get(
            f"/api/paper/{self.paper.id}/comments/?ordering=BEST&ascending=FALSE"
        )

        # Assert
        results = res.data["results"]
        self.assertEqual(results[0]["id"], verified.data["id"])
        self.assertEqual(results[1]["id"], unverified.data["id"])

    def test_best_ordering_trusted_user_counts_like_verified(self):
        """An unverified author with a trusted risk score gets the same boost
        as a verified one, so more upvotes put them on top."""
        # Arrange
        verified = self._create_paper_comment(self.paper.id, self.verified_user)
        trusted = self._create_paper_comment(self.paper.id, self.user_1)
        RiskScore.objects.update_or_create(
            user=self.user_1, defaults={"score": TRUSTED_THRESHOLD}
        )
        RhCommentModel.objects.filter(id=trusted.data["id"]).update(score=2)

        # Act
        self.client.force_authenticate(self.user_1)
        res = self.client.get(
            f"/api/paper/{self.paper.id}/comments/?ordering=BEST&ascending=FALSE"
        )

        # Assert
        results = res.data["results"]
        self.assertEqual(results[0]["id"], trusted.data["id"])
        self.assertEqual(results[1]["id"], verified.data["id"])

    def test_best_ordering_untrusted_risk_score_gets_no_boost(self):
        """A risk score below the trusted threshold doesn't count."""
        # Arrange
        verified = self._create_paper_comment(self.paper.id, self.verified_user)
        untrusted = self._create_paper_comment(self.paper.id, self.user_1)
        RiskScore.objects.update_or_create(
            user=self.user_1, defaults={"score": TRUSTED_THRESHOLD - 1}
        )
        RhCommentModel.objects.filter(id=untrusted.data["id"]).update(score=2)

        # Act
        self.client.force_authenticate(self.user_1)
        res = self.client.get(
            f"/api/paper/{self.paper.id}/comments/?ordering=BEST&ascending=FALSE"
        )

        # Assert
        results = res.data["results"]
        self.assertEqual(results[0]["id"], verified.data["id"])
        self.assertEqual(results[1]["id"], untrusted.data["id"])

    def test_best_ordering_review_assessed_outranks_verified(self):
        """For reviews, is_assessed should still outrank weighted_score."""
        # Arrange
        assessed = self._create_review_comment(self.paper.id, self.user_1)
        verified = self._create_review_comment(self.paper.id, self.verified_user)
        Review.objects.create(
            content_type=ContentType.objects.get_for_model(RhCommentModel),
            object_id=assessed.data["id"],
            created_by=self.user_1,
            is_assessed=True,
        )

        # Act
        self.client.force_authenticate(self.user_1)
        res = self.client.get(
            f"/api/paper/{self.paper.id}/comments/?filtering=REVIEW&ordering=BEST&ascending=FALSE"
        )

        # Assert
        results = res.data["results"]
        self.assertEqual(results[0]["id"], assessed.data["id"])
        self.assertEqual(results[1]["id"], verified.data["id"])

    def test_best_ordering_review_verified_ranks_higher_within_same_assessed_tier(self):
        """Within the same is_assessed tier, verified user's review should
        sort above unverified user's review."""
        # Arrange
        unverified = self._create_review_comment(self.paper.id, self.user_1)
        verified = self._create_review_comment(self.paper.id, self.verified_user)

        # Act
        self.client.force_authenticate(self.user_1)
        res = self.client.get(
            f"/api/paper/{self.paper.id}/comments/?filtering=REVIEW&ordering=BEST&ascending=FALSE"
        )

        # Assert
        results = res.data["results"]
        self.assertEqual(results[0]["id"], verified.data["id"])
        self.assertEqual(results[1]["id"], unverified.data["id"])

    def _create_private_comment(self):
        comment = create_rh_comment(paper=self.paper, created_by=self.user_1)
        Permission.objects.create(
            access_type=ADMIN,
            content_type=ContentType.objects.get_for_model(comment.thread),
            object_id=comment.thread_id,
            user=self.user_1,
        )
        return comment

    def test_get_comment_hides_private_comment(self):
        # Arrange
        comment = self._create_private_comment()
        url = f"/api/paper/{self.paper.id}/comments/{comment.id}/get_comment/"

        for user in (None, self.user_2):
            with self.subTest(user=user):
                self.client.force_authenticate(user)

                # Act
                response = self.client.get(url)

                # Assert
                self.assertEqual(response.status_code, 404)

    def test_get_comment_returns_private_comment_to_participant(self):
        # Arrange
        comment = self._create_private_comment()
        self.client.force_authenticate(self.user_1)

        # Act
        response = self.client.get(
            f"/api/paper/{self.paper.id}/comments/{comment.id}/get_comment/"
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id"], comment.id)

    def test_get_comment_returns_public_comment_to_anonymous(self):
        # Arrange
        comment = create_rh_comment(paper=self.paper, created_by=self.user_1)
        self.client.force_authenticate(None)

        # Act
        response = self.client.get(
            f"/api/paper/{self.paper.id}/comments/{comment.id}/get_comment/"
        )

        # Assert
        self.assertEqual(response.status_code, 200)

    def test_retrieve_hides_private_comment_for_any_privacy_type(self):
        # Arrange
        comment = self._create_private_comment()
        url = f"/api/paper/{self.paper.id}/comments/{comment.id}/"

        for user in (None, self.user_2):
            for query in ("", "?privacy_type=WORKSPACE", "?privacy_type=PUBLIC"):
                with self.subTest(user=user, query=query):
                    self.client.force_authenticate(user)

                    # Act
                    response = self.client.get(f"{url}{query}")

                    # Assert
                    self.assertEqual(response.status_code, 404)
