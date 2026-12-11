from django.test import TestCase

from note.models import NoteContent
from note.services.note_block_service import (
    MAX_BLOCKS_PER_READ,
    NoteBlockService,
    NotePublishedError,
)
from note.tests.helpers import create_note
from researchhub_document.helpers import create_post
from researchhub_document.related_models.constants.document_type import GRANT
from user.tests.helpers import create_random_authenticated_user


class NoteBlockServiceReadTests(TestCase):
    def setUp(self):
        user = create_random_authenticated_user("note_block_reader")
        self.note, _ = create_note(user, organization=None)
        self.service = NoteBlockService()

    def test_rejects_a_negative_start(self):
        # Act
        with self.assertRaises(ValueError) as raised:
            self.service.read(self.note, start=-1)

        # Assert
        self.assertEqual(str(raised.exception), "start_block must be at least 0")

    def test_rejects_a_limit_outside_the_window_size(self):
        for limit in (-1, 0, MAX_BLOCKS_PER_READ + 1):
            with self.subTest(limit=limit):
                # Act
                with self.assertRaises(ValueError) as raised:
                    self.service.read(self.note, limit=limit)

                # Assert
                self.assertEqual(
                    str(raised.exception),
                    f"max_blocks must be between 1 and {MAX_BLOCKS_PER_READ}",
                )


class NoteBlockServicePublishedTests(TestCase):
    def setUp(self):
        self.user = create_random_authenticated_user("note_block_publisher")
        self.note, _ = create_note(self.user, organization=None, title="Draft")
        self.service = NoteBlockService()
        # The caller's instance caches "no post" before publishing links one.
        self.assertFalse(hasattr(self.note, "post"))
        post = create_post(created_by=self.user, document_type=GRANT)
        post.note_id = self.note.id
        post.save(update_fields=["note"])

    def test_refuses_to_edit_a_note_published_after_it_was_loaded(self):
        # Act
        with self.assertRaises(NotePublishedError):
            self.service.edit(
                self.note,
                user=self.user,
                expected_version_id=None,
                edits=[{"op": "insert", "at": 0, "blocks": ["Late"]}],
                created_via=NoteContent.CREATED_VIA_MCP,
                allow_published=False,
            )

        # Assert
        self.assertFalse(
            NoteContent.objects.filter(
                note=self.note, created_via=NoteContent.CREATED_VIA_MCP
            ).exists()
        )

    def test_refuses_to_rename_a_note_published_after_it_was_loaded(self):
        # Act
        with self.assertRaises(NotePublishedError):
            self.service.rename(self.note, "Renamed", allow_published=False)

        # Assert
        self.note.refresh_from_db()
        self.assertEqual(self.note.title, "Draft")
