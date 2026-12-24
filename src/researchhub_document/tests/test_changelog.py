from datetime import UTC, datetime

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from discussion.constants.flag_reasons import SPAM
from discussion.models import Flag
from researchhub_document.helpers import create_post
from researchhub_document.models import ResearchhubPost, ResearchhubUnifiedDocument
from researchhub_document.related_models.constants.document_type import (
    CHANGELOG,
    DISCUSSION,
)
from researchhub_document.views.researchhub_post_views import (
    MIN_POST_BODY_LENGTH,
    MIN_POST_TITLE_LENGTH,
)
from user.tests.helpers import create_random_default_user


def _post_payload(user, **overrides):
    return {
        "document_type": CHANGELOG,
        "created_by": user.id,
        "full_src": "body",
        "renderable_text": "x" * MIN_POST_BODY_LENGTH,
        "title": "x" * MIN_POST_TITLE_LENGTH,
        **overrides,
    }


class ChangelogPublishTests(APITestCase):
    def setUp(self):
        self.moderator = create_random_default_user("changelog_mod", moderator=True)
        self.user = create_random_default_user("changelog_user")

    def test_moderator_publishes_approved_changelog(self):
        # Arrange
        self.client.force_authenticate(self.moderator)

        # Act
        response = self.client.post(
            "/api/researchhubpost/", _post_payload(self.moderator)
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        post = ResearchhubPost.objects.get(id=response.data["id"])
        self.assertEqual(post.document_type, CHANGELOG)
        self.assertEqual(post.unified_document.document_type, CHANGELOG)
        self.assertEqual(
            post.unified_document.status, ResearchhubUnifiedDocument.APPROVED
        )

    def test_non_moderator_cannot_publish_changelog(self):
        # Arrange
        self.client.force_authenticate(self.user)

        # Act
        response = self.client.post("/api/researchhubpost/", _post_payload(self.user))

        # Assert
        self.assertEqual(response.status_code, 403)
        self.assertFalse(ResearchhubPost.objects.filter(created_by=self.user).exists())

    def test_existing_post_cannot_become_changelog(self):
        # Arrange
        post = create_post(created_by=self.moderator, document_type=DISCUSSION)
        self.client.force_authenticate(self.moderator)

        # Act
        response = self.client.put(
            f"/api/researchhubpost/{post.id}/",
            _post_payload(self.moderator, post_id=post.id, authors=[]),
        )

        # Assert
        self.assertEqual(response.status_code, 400)
        post.refresh_from_db()
        self.assertEqual(post.document_type, DISCUSSION)
        self.assertEqual(post.unified_document.document_type, DISCUSSION)

    def test_non_moderator_cannot_edit_changelog(self):
        # Arrange
        post = create_post(created_by=self.user, document_type=CHANGELOG)
        self.client.force_authenticate(self.user)

        # Act
        response = self.client.put(
            f"/api/researchhubpost/{post.id}/",
            _post_payload(self.user, post_id=post.id, title="y" * 30),
        )

        # Assert
        self.assertEqual(response.status_code, 403)
        post.refresh_from_db()
        self.assertNotEqual(post.title, "y" * 30)

    def test_editing_changelog_keeps_its_type(self):
        # Arrange
        post = create_post(created_by=self.moderator, document_type=CHANGELOG)
        self.client.force_authenticate(self.moderator)

        # Act
        response = self.client.put(
            f"/api/researchhubpost/{post.id}/",
            _post_payload(
                self.moderator,
                post_id=post.id,
                document_type=DISCUSSION,
                authors=[],
            ),
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        post.refresh_from_db()
        self.assertEqual(post.document_type, CHANGELOG)


class ChangelogListTests(APITestCase):
    def setUp(self):
        self.moderator = create_random_default_user("changelog_author", moderator=True)

    def test_lists_public_changelogs_newest_first(self):
        # Arrange
        older = create_post(
            title="Older", created_by=self.moderator, document_type=CHANGELOG
        )
        newer = create_post(
            title="Newer", created_by=self.moderator, document_type=CHANGELOG
        )
        ResearchhubPost.objects.filter(id=older.id).update(
            created_date=datetime(2026, 1, 1, tzinfo=UTC)
        )
        create_post(
            title="Discussion", created_by=self.moderator, document_type=DISCUSSION
        )
        removed = create_post(
            title="Removed", created_by=self.moderator, document_type=CHANGELOG
        )
        ResearchhubUnifiedDocument.objects.filter(
            id=removed.unified_document_id
        ).update(is_removed=True)
        private = create_post(
            title="Private", created_by=self.moderator, document_type=CHANGELOG
        )
        ResearchhubUnifiedDocument.objects.filter(
            id=private.unified_document_id
        ).update(is_public=False)

        # Act
        response = self.client.get("/api/researchhubpost/changelog/")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 2)
        self.assertEqual(
            [post["id"] for post in response.data["results"]], [newer.id, older.id]
        )

    def test_moderators_see_the_public_list(self):
        # Arrange
        moderator = create_random_default_user("changelog_list_mod", moderator=True)
        pending = create_post(
            title="Pending", created_by=self.moderator, document_type=CHANGELOG
        )
        ResearchhubUnifiedDocument.objects.filter(
            id=pending.unified_document_id
        ).update(status=ResearchhubUnifiedDocument.PENDING)
        self.client.force_authenticate(moderator)

        # Act
        response = self.client.get("/api/researchhubpost/changelog/")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["results"], [])

    def test_paginates_with_page_size(self):
        # Arrange
        for index in range(3):
            create_post(
                title=f"Changelog {index}",
                created_by=self.moderator,
                document_type=CHANGELOG,
            )

        # Act
        response = self.client.get("/api/researchhubpost/changelog/?page_size=2")

        # Assert
        self.assertEqual(response.data["count"], 3)
        self.assertEqual(len(response.data["results"]), 2)
        self.assertIsNotNone(response.data["next"])

    def test_query_count_does_not_grow_with_page_size(self):
        # Arrange
        reader = create_random_default_user("changelog_reader")
        for index in range(6):
            create_post(
                title=f"Changelog {index}",
                created_by=self.moderator,
                document_type=CHANGELOG,
            )
        self.client.force_authenticate(reader)
        url = "/api/researchhubpost/changelog/?page_size="
        self.client.get(f"{url}1")  # Warm the content type cache.

        # Act
        with CaptureQueriesContext(connection) as short_page:
            self.client.get(f"{url}2")
        with CaptureQueriesContext(connection) as long_page:
            response = self.client.get(f"{url}6")

        # Assert
        self.assertEqual(len(response.data["results"]), 6)
        self.assertEqual(len(long_page), len(short_page))

    def test_readers_see_only_their_own_flag(self):
        # Arrange
        reader = create_random_default_user("flagging_reader")
        flagged = create_post(
            title="Flagged", created_by=self.moderator, document_type=CHANGELOG
        )
        Flag.objects.create(created_by=reader, item=flagged, reason=SPAM)
        other = create_post(
            title="Other", created_by=self.moderator, document_type=CHANGELOG
        )
        Flag.objects.create(created_by=self.moderator, item=other, reason=SPAM)
        self.client.force_authenticate(reader)

        # Act
        response = self.client.get("/api/researchhubpost/changelog/")

        # Assert
        flags = {post["id"]: post["user_flag"] for post in response.data["results"]}
        self.assertEqual(flags[flagged.id]["created_by"], reader.id)
        self.assertIsNone(flags[other.id])


class LatestChangelogTests(APITestCase):
    def test_returns_newest_public_changelog(self):
        # Arrange
        moderator = create_random_default_user("latest_author", moderator=True)
        create_post(title="Older", created_by=moderator, document_type=CHANGELOG)
        newer = create_post(
            title="Newer", created_by=moderator, document_type=CHANGELOG
        )
        create_post(title="Discussion", created_by=moderator, document_type=DISCUSSION)

        # Act
        response = self.client.get("/api/researchhubpost/changelog/latest/")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id"], newer.id)

    def test_returns_null_without_changelogs(self):
        # Act
        response = self.client.get("/api/researchhubpost/changelog/latest/")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data)
