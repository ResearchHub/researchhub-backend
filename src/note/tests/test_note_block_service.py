from django.test import TestCase

from note.services.note_block_service import MAX_BLOCKS_PER_READ, NoteBlockService
from note.tests.helpers import create_note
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
