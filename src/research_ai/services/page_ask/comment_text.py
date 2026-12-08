"""Readable text of a review or update comment.

``RhCommentModel.plain_text`` joins TipTap text nodes with no separator, so
paragraphs run together. This keeps block breaks and list items, so quotes can
be matched and read as the page shows them.
"""

import json

from research_ai.services.page_ask.html_sections import tidy_text
from researchhub_comment.constants.rh_comment_content_types import TIPTAP
from researchhub_comment.related_models.rh_comment_model import RhCommentModel

_TIPTAP_BLOCKS = frozenset(
    (
        "paragraph",
        "heading",
        "blockquote",
        "codeBlock",
        "bulletList",
        "orderedList",
        "taskList",
        "table",
        "tableRow",
        "horizontalRule",
    )
)
_TIPTAP_ITEMS = frozenset(("listItem", "taskItem"))
_HIDDEN_NODES = frozenset(("image", "mention_hidden"))


def comment_text(comment: RhCommentModel) -> str:
    content = comment.comment_content_json
    if not content:
        return ""
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError, TypeError:
            return ""
    if comment.comment_content_type == TIPTAP or (
        isinstance(content, dict) and "ops" not in content
    ):
        return tidy_text(_tiptap_text(content))
    return tidy_text(_quill_text(content))


def _tiptap_text(node) -> str:
    if isinstance(node, list):
        return "".join(_tiptap_text(child) for child in node)
    if not isinstance(node, dict):
        return ""
    kind = node.get("type")
    if kind == "text":
        text = node.get("text")
        return text if isinstance(text, str) else ""
    if kind == "hardBreak":
        return "\n"
    if kind in _HIDDEN_NODES:
        return ""
    inner = _tiptap_text(node.get("content") or [])
    if kind in _TIPTAP_ITEMS:
        return f"\n- {inner.strip()}\n"
    if kind == "tableCell" or kind == "tableHeader":
        return f"{inner.strip()} | "
    if kind in _TIPTAP_BLOCKS:
        return f"\n\n{inner}\n\n"
    return inner


def _quill_text(content) -> str:
    ops = content.get("ops", []) if isinstance(content, dict) else []
    return "".join(
        op["insert"]
        for op in ops
        if isinstance(op, dict) and isinstance(op.get("insert"), str)
    )
