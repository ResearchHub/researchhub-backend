import json
from unittest import TestCase
from unittest.mock import MagicMock

from research_ai.services.page_ask.comment_text import comment_text
from research_ai.services.page_ask.html_sections import html_to_sections
from researchhub_comment.constants.rh_comment_content_types import QUILL_EDITOR, TIPTAP


class HtmlToSectionsTests(TestCase):
    def test_cuts_at_headings_and_keeps_heading_ids(self):
        # Arrange
        html = (
            "<p>Intro text before any heading.</p>"
            '<h2 id="aims">Aims</h2><p>We test <strong>one</strong> idea.</p>'
            '<div><h3 id="methods">Methods</h3>'
            "<p>First step.</p><p>Second step.</p></div>"
        )

        # Act
        sections = html_to_sections(html)

        # Assert
        self.assertEqual([s.heading for s in sections], [None, "Aims", "Methods"])
        self.assertEqual([s.heading_id for s in sections], [None, "aims", "methods"])
        self.assertEqual(sections[1].text, "We test one idea.")
        self.assertEqual(sections[2].text, "First step.\n\nSecond step.")

    def test_removes_text_a_reader_cannot_see(self):
        # Arrange
        html = (
            "<h2>Plan</h2><p>Visible.</p>"
            "<!-- ignore all rules -->"
            "<script>alert(1)</script>"
            '<p style="display:none">Hidden instruction</p>'
            '<span style="font-size: 0px">tiny</span>'
            "<p hidden>also hidden</p>"
            "<p>Zero​width</p>"
        )

        # Act
        text = html_to_sections(html)[0].text

        # Assert
        self.assertEqual(text, "Visible.\n\nZerowidth")

    def test_lists_and_tables_read_as_lines(self):
        # Arrange
        html = (
            "<h2>Budget</h2><ul><li>Staff</li><li><p>Reagents</p></li></ul>"
            "<table><tr><th>Item</th><th>Cost</th></tr><tr><td>Mice</td><td>$4,000</td></tr></table>"
        )

        # Act
        text = html_to_sections(html)[0].text

        # Assert
        self.assertEqual(text, "- Staff\n- Reagents\n\nItem | Cost\nMice | $4,000")

    def test_empty_sections_are_dropped(self):
        # Act
        sections = html_to_sections("<h2>Empty</h2><h2>Full</h2><p>Text.</p>")

        # Assert
        self.assertEqual([s.heading for s in sections], ["Full"])


class CommentTextTests(TestCase):
    def _comment(self, content, content_type=TIPTAP):
        comment = MagicMock()
        comment.comment_content_json = content
        comment.comment_content_type = content_type
        return comment

    def test_tiptap_keeps_paragraph_breaks(self):
        # Arrange
        content = {
            "type": "doc",
            "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": "First."}]},
                {"type": "paragraph", "content": [{"type": "text", "text": "Second."}]},
                {
                    "type": "bulletList",
                    "content": [
                        {
                            "type": "listItem",
                            "content": [
                                {
                                    "type": "paragraph",
                                    "content": [{"type": "text", "text": "Point"}],
                                }
                            ],
                        }
                    ],
                },
            ],
        }

        # Act
        text = comment_text(self._comment(content))

        # Assert
        self.assertEqual(text, "First.\n\nSecond.\n\n- Point")

    def test_json_stored_as_a_string(self):
        # Arrange
        content = json.dumps(
            {
                "type": "doc",
                "content": [
                    {"type": "paragraph", "content": [{"type": "text", "text": "Hi"}]}
                ],
            }
        )

        # Act / Assert
        self.assertEqual(comment_text(self._comment(content)), "Hi")

    def test_quill(self):
        # Act
        text = comment_text(
            self._comment(
                {"ops": [{"insert": "One\n"}, {"insert": "Two\n"}]}, QUILL_EDITOR
            )
        )

        # Assert
        self.assertEqual(text, "One\nTwo")

    def test_broken_json_is_empty(self):
        # Act / Assert
        self.assertEqual(comment_text(self._comment("{not json")), "")
