"""A proposal's stored HTML body as plain-text sections, cut at headings.

Plain text, not Markdown: quotes are matched against this text and shown to
readers, so it must read as the page does, with no syntax left over. Text a
reader cannot see (comments, scripts, hidden elements, zero-width characters)
is removed first, so it cannot steer the model.
"""

import re
from dataclasses import dataclass

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

_HEADINGS = ("h1", "h2", "h3")
_MINOR_HEADINGS = ("h4", "h5", "h6")
_DROPPED_TAGS = (
    "script",
    "style",
    "noscript",
    "template",
    "svg",
    "iframe",
    "object",
    "embed",
    "head",
    "title",
    "meta",
    "link",
    "img",
    "button",
    "input",
    "select",
    "textarea",
    "form",
)
_BLOCK_TAGS = frozenset(
    (
        "p",
        "div",
        "section",
        "article",
        "main",
        "header",
        "footer",
        "aside",
        "blockquote",
        "pre",
        "figure",
        "figcaption",
        "ul",
        "ol",
        "dl",
        "dt",
        "dd",
        "table",
        "thead",
        "tbody",
        "tfoot",
        "hr",
        *_MINOR_HEADINGS,
    )
)
_HIDDEN_STYLE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0(?![.\d]*[1-9])"
    r"|opacity\s*:\s*0(?![.\d]*[1-9])",
    re.IGNORECASE,
)
ZERO_WIDTH = re.compile("[​‌‍⁠﻿­]")
_SPACES = re.compile(r"[ \t\f\v  -   　]+")
_BLANK_LINES = re.compile(r"\n{3,}")


@dataclass(frozen=True)
class Section:
    heading: str | None
    heading_id: str | None
    text: str


def html_to_sections(html: str) -> list[Section]:
    """Sections in page order. Text before the first heading is a section with
    no heading. Sections with no text are left out."""
    soup = BeautifulSoup(html or "", "lxml")
    _strip_invisible(soup)
    root = soup.body or soup

    sections: list[Section] = []
    heading: str | None = None
    heading_id: str | None = None
    parts: list[str] = []

    def flush():
        text = tidy_text("".join(parts))
        if text:
            sections.append(Section(heading, heading_id, text))

    for kind, value, element_id in _walk(root):
        if kind == "heading":
            flush()
            parts = []
            heading = value or None
            heading_id = element_id or None
        else:
            parts.append(value)
    flush()
    return sections


def tidy_text(text: str) -> str:
    """Collapse runs of spaces in each line and of blank lines."""
    text = ZERO_WIDTH.sub("", text)
    lines = [_SPACES.sub(" ", line).strip() for line in text.split("\n")]
    return _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()


def _strip_invisible(soup: BeautifulSoup) -> None:
    for comment in soup.find_all(string=lambda value: isinstance(value, Comment)):
        comment.extract()
    for tag in soup(_DROPPED_TAGS):
        tag.decompose()
    for tag in soup.find_all(True):
        if tag.decomposed:
            continue
        style = tag.get("style") or ""
        if (
            tag.has_attr("hidden")
            or tag.get("aria-hidden") == "true"
            or _HIDDEN_STYLE.search(style)
        ):
            tag.decompose()


def _walk(node):
    """Yields ``("heading", text, id)`` for major headings and
    ``("text", text, None)`` for everything else, in document order."""
    for child in node.children:
        if isinstance(child, Comment):
            continue
        if isinstance(child, NavigableString):
            yield "text", str(child).replace("\n", " "), None
            continue
        if not isinstance(child, Tag):
            continue
        name = child.name
        if name in _HEADINGS:
            yield "heading", _inline_text(child), child.get("id")
        elif name == "br":
            yield "text", "\n", None
        elif name == "li":
            # Paragraphs inside an item stay on the item's lines.
            inner = tidy_text("".join(value for _, value, _ in _walk(child)))
            yield "text", "\n- " + re.sub(r"\n+", "\n  ", inner), None
        elif name == "tr":
            cells = [
                _inline_text(cell)
                for cell in child.find_all(("td", "th"), recursive=False)
            ]
            yield "text", "\n" + " | ".join(cell for cell in cells if cell), None
        elif name in _BLOCK_TAGS:
            yield "text", "\n\n", None
            yield from _walk(child)
            yield "text", "\n\n", None
        else:
            yield from _walk(child)


def _inline_text(tag: Tag) -> str:
    return tidy_text(" ".join(tag.stripped_strings)).replace("\n", " ")
