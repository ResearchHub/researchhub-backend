from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.test import APITestCase

from note.models import NoteContent
from note.tests.helpers import create_note
from researchhub_access_group.constants import ADMIN, VIEWER
from researchhub_access_group.models import Permission
from researchhub_document.models import ResearchhubUnifiedDocument

DOC = '{"type": "doc", "content": []}'


class NoteVersionsApiTests(APITestCase):
    def setUp(self):
        user_model = get_user_model()
        self.author = user_model.objects.create_user(
            username="author@researchhub_test.com",
            email="author@researchhub_test.com",
            first_name="Ada",
            last_name="Writer",
        )
        self.viewer = user_model.objects.create_user(
            username="viewer@researchhub_test.com",
            email="viewer@researchhub_test.com",
        )
        self.outsider = user_model.objects.create_user(
            username="outsider@researchhub_test.com",
            email="outsider@researchhub_test.com",
        )
        # The helper's seed version has plain text only: not listed.
        self.note, _ = create_note(self.author, organization=None)
        doc_ct = ContentType.objects.get_for_model(ResearchhubUnifiedDocument)
        for user, access_type in ((self.author, ADMIN), (self.viewer, VIEWER)):
            Permission.objects.create(
                access_type=access_type,
                content_type=doc_ct,
                object_id=self.note.unified_document.id,
                user=user,
            )
        self.start = timezone.now() - timedelta(hours=2)

    def _version(self, minutes, created_via, created_by=None, parent=None):
        version = NoteContent.objects.create(
            note=self.note,
            json=DOC,
            created_via=created_via,
            created_by=created_by,
            parent_version=parent,
        )
        # created_date is auto_now_add, so it is set after the fact.
        NoteContent.objects.filter(id=version.id).update(
            created_date=self.start + timedelta(minutes=minutes)
        )
        return version

    def test_lists_versions_newest_first_folding_editor_autosaves(self):
        # Arrange: a typing session, an assistant edit, another session
        # broken by a long pause.
        editor = NoteContent.CREATED_VIA_EDITOR
        self._version(0, editor, self.author)
        first_session_end = self._version(3, editor, self.author)
        agent = self._version(4, NoteContent.CREATED_VIA_AGENT, self.author)
        second_session = self._version(5, editor, self.author)
        after_pause_start = self._version(30, editor, self.author)
        after_pause_end = self._version(32, editor, self.author)
        self.client.force_authenticate(self.viewer)

        # Act
        response = self.client.get(f"/api/note/{self.note.id}/versions/")

        # Assert
        self.assertEqual(response.status_code, 200)
        results = response.data["results"]
        self.assertEqual(
            [(entry["id"], entry["version_count"]) for entry in results],
            [
                (after_pause_end.id, 2),
                (second_session.id, 1),
                (agent.id, 1),
                (first_session_end.id, 2),
            ],
        )
        self.assertEqual(results[0]["created_via"], editor)
        self.assertEqual(results[2]["created_via"], NoteContent.CREATED_VIA_AGENT)
        self.assertEqual(
            results[0]["created_by"],
            {"id": self.author.id, "first_name": "Ada", "last_name": "Writer"},
        )
        self.assertEqual(
            parse_datetime(results[0]["first_created_date"]),
            NoteContent.objects.get(id=after_pause_start.id).created_date,
        )
        self.assertEqual(response.data["latest_version"], after_pause_end.id)

    def test_a_restore_starts_its_own_entry(self):
        # Arrange: an assistant edit, a typing session, then a restore of the
        # assistant's version two minutes later, typed on after.
        editor = NoteContent.CREATED_VIA_EDITOR
        agent = self._version(0, NoteContent.CREATED_VIA_AGENT, self.author)
        self._version(10, editor, self.author, parent=agent)
        before_restore = self._version(12, editor, self.author)
        self._version(14, editor, self.author, parent=agent)
        after_restore = self._version(15, editor, self.author)
        self.client.force_authenticate(self.author)

        # Act
        response = self.client.get(f"/api/note/{self.note.id}/versions/")

        # Assert: the note just before the restore is still listed.
        results = response.data["results"]
        self.assertEqual(
            [(entry["id"], entry["version_count"]) for entry in results],
            [(after_restore.id, 2), (before_restore.id, 2), (agent.id, 1)],
        )
        self.assertEqual(results[0]["restored_from"]["id"], agent.id)
        self.assertIsNone(results[1]["restored_from"])

    def test_hidden_from_users_without_access(self):
        # Arrange
        self._version(0, NoteContent.CREATED_VIA_EDITOR, self.author)
        self.client.force_authenticate(self.outsider)

        # Act
        response = self.client.get(f"/api/note/{self.note.id}/versions/")

        # Assert
        self.assertEqual(response.status_code, 404)
