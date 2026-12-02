"""Checks on model output before anyone sees it.

- Quotes must be found, verbatim after normalization, in a page source. A quote
  that is not found is dropped with its markers; the rest are renumbered.
- The answer loses links, images, HTML and headings.
- Chip labels and follow-ups must be short questions about this page, with no
  names, links, verdict wording or numbers the page does not state.
"""

import re
import unicodedata
from dataclasses import dataclass, field

from ai_peer_review.services.proposal_review_scoring import parse_json_response
from research_ai.prompts.page_ask_prompts import META_SEPARATOR
from research_ai.services.page_ask.context import PageContext, PageSource
from research_ai.services.page_ask.html_sections import ZERO_WIDTH

QUOTE_MIN_CHARS = 20
QUOTE_MAX_CHARS = 300
LABEL_MIN_CHARS = 15
LABEL_MAX_CHARS = 70
REFUSAL_KINDS = frozenset(("verdict", "advice", "person", "off_page", "other"))
NOT_STATED = "not stated on this page"

_QUOTE_CHARS = {
    "‘": "'",
    "’": "'",
    "‚": "'",
    "‛": "'",
    "′": "'",
    "“": '"',
    "”": '"',
    "„": '"',
    "‟": '"',
    "″": '"',
    "‐": "-",
    "‑": "-",
    "‒": "-",
    "–": "-",
    "—": "-",
    "―": "-",
    "−": "-",
}
_EMPHASIS = frozenset("*_`~")
_GAP = re.compile(r"\s*(?:…|\.\.\.|\[\.\.\.\]|\[…\])\s*")

_MARKER = re.compile(r"\[(\d+(?:\s*,\s*\d+)*)\]")
_HTML_TAG = re.compile(r"</?[A-Za-z][^>]*>")
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_LINK_DEFINITION = re.compile(r"^\s*\[[^\]]+\]:\s*\S+.*$", re.MULTILINE)
_URL = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*", re.MULTILINE)
_FENCE = re.compile(r"^\s*```.*$", re.MULTILINE)
_BLANK_LINES = re.compile(r"\n{3,}")

_LABEL_FORBIDDEN = re.compile(
    r"[@#*_\[\]<>`|~\\{}]|https?:|www\.|\S+\.(?:com|org|io)\b"
)
_NUMBER = re.compile(r"\d[\d,.]*")
_WORD = re.compile(r"[a-z][a-z'-]+")
_BLOCKED = (
    "best",
    "worst",
    "worth funding",
    "worth it",
    "should i fund",
    "should i back",
    "guaranteed",
    "guarantee",
    "scam",
    "fraud",
    "revolutionary",
    "breakthrough",
    "invest",
    "buy",
    "game-changing",
    "game changer",
)
_STOPWORDS = frozenset(
    (
        "about",
        "above",
        "after",
        "again",
        "against",
        "also",
        "among",
        "and",
        "any",
        "are",
        "because",
        "been",
        "before",
        "being",
        "between",
        "both",
        "but",
        "can",
        "could",
        "does",
        "doing",
        "down",
        "during",
        "each",
        "few",
        "from",
        "further",
        "have",
        "having",
        "here",
        "how",
        "into",
        "its",
        "itself",
        "just",
        "more",
        "most",
        "much",
        "must",
        "need",
        "only",
        "other",
        "over",
        "same",
        "should",
        "some",
        "such",
        "than",
        "that",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "under",
        "until",
        "very",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "whom",
        "why",
        "will",
        "with",
        "within",
        "without",
        "would",
        "your",
        "this",
        "proposal",
        "project",
        "study",
        "research",
        "work",
        "plan",
        "team",
        "does",
        "main",
    )
)


@dataclass(frozen=True)
class RawSource:
    n: int
    source: str
    quote: str


@dataclass
class ParsedAnswer:
    markdown: str
    sources: list[RawSource] = field(default_factory=list)
    followups: list[str] = field(default_factory=list)
    refusal_kind: str | None = None
    meta_found: bool = False


@dataclass(frozen=True)
class QuoteMatch:
    source: PageSource
    wording: str


# -- normalization and quote lookup -------------------------------------------


def normalize_with_map(text: str) -> tuple[str, list[int]]:
    """``text`` normalized for matching, and for each normalized character the
    index of the original character it came from."""
    out: list[str] = []
    positions: list[int] = []
    previous_space = True
    for index, char in enumerate(text):
        if ZERO_WIDTH.match(char) or char in _EMPHASIS:
            continue
        for piece in unicodedata.normalize("NFKC", _QUOTE_CHARS.get(char, char)):
            piece = _QUOTE_CHARS.get(piece, piece)
            if piece.isspace():
                if previous_space:
                    continue
                piece = " "
                previous_space = True
            else:
                previous_space = False
            for lowered in piece.lower():
                out.append(lowered)
                positions.append(index)
    while out and out[-1] == " ":
        out.pop()
        positions.pop()
    return "".join(out), positions


def normalize(text: str) -> str:
    return normalize_with_map(text)[0]


def find_quote(
    quote: str, sources: list[PageSource], preferred_key: str | None = None
) -> QuoteMatch | None:
    """Where ``quote`` occurs: in the named source first, then any other.
    One gap (``…``) is allowed when both halves occur, in order, in one
    source."""
    quote = (quote or "").strip().strip("\"'“”")
    parts = [part for part in _GAP.split(quote) if part.strip()]
    if not parts or len(parts) > 2:
        return None
    length = sum(len(part) for part in parts)
    if length < QUOTE_MIN_CHARS or length > QUOTE_MAX_CHARS:
        return None
    needles = [normalize(part) for part in parts]
    if any(not needle for needle in needles):
        return None

    ordered = sorted(sources, key=lambda s: s.key != preferred_key)
    for source in ordered:
        if not source.quotable:
            continue
        haystack, positions = normalize_with_map(source.text)
        spans = []
        start = 0
        for needle in needles:
            found = haystack.find(needle, start)
            if found < 0:
                break
            end = found + len(needle)
            spans.append((positions[found], positions[end - 1] + 1))
            start = end
        else:
            wording = " … ".join(source.text[a:b].strip() for a, b in spans)
            return QuoteMatch(source, wording)
    return None


# -- answer parsing and cleaning ---------------------------------------------


def parse_answer(raw: str) -> ParsedAnswer:
    """Split the model's output at the meta line. A missing or broken meta
    block leaves an answer with no sources, never raw output."""
    text = raw or ""
    before, separator, after = text.partition(META_SEPARATOR)
    parsed = ParsedAnswer(markdown=before.strip(), meta_found=bool(separator))
    if not separator:
        return parsed
    try:
        meta = parse_json_response(after)
    except ValueError:
        return parsed
    if not isinstance(meta, dict):
        return parsed

    for item in meta.get("sources") or []:
        if not isinstance(item, dict):
            continue
        try:
            n = int(item.get("n"))
        except TypeError, ValueError:
            continue
        source = item.get("source")
        quote = item.get("quote")
        if isinstance(source, str) and isinstance(quote, str):
            parsed.sources.append(RawSource(n, source.strip(), quote))
    parsed.followups = [
        f.strip() for f in meta.get("followups") or [] if isinstance(f, str)
    ]
    refusal = meta.get("refusal")
    if isinstance(refusal, str) and refusal.strip():
        kind = refusal.strip().lower()
        parsed.refusal_kind = kind if kind in REFUSAL_KINDS else "other"
    return parsed


def clean_markdown(markdown: str) -> str:
    """Links keep their text; images, raw HTML, bare URLs, headings and code
    fences go."""
    text = markdown or ""
    text = _IMAGE.sub("", text)
    text = _LINK.sub(r"\1", text)
    text = _LINK_DEFINITION.sub("", text)
    text = _HTML_TAG.sub("", text)
    text = _URL.sub("", text)
    text = _HEADING.sub("", text)
    text = _FENCE.sub("", text)
    # A meta separator the model wrote twice, or text after a truncated one.
    text = text.replace(META_SEPARATOR, "")
    text = ZERO_WIDTH.sub("", text)
    lines = [_tidy_line(line) for line in text.split("\n")]
    return _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()


def _tidy_line(line: str) -> str:
    # Keep list indentation; collapse the gaps removed links and images leave.
    body = line.lstrip(" ")
    indent = line[: len(line) - len(body)]
    return indent + re.sub(r"[ \t]{2,}", " ", body).rstrip()


def renumber_markers(markdown: str, mapping: dict[int, int]) -> str:
    """Rewrite ``[n]`` markers through ``mapping``; markers with no entry are
    removed. ``[1, 2]`` becomes ``[1][2]``."""

    def replace(match: re.Match) -> str:
        numbers = [int(part) for part in match.group(1).split(",")]
        kept = [mapping[n] for n in numbers if n in mapping]
        return "".join(f"[{n}]" for n in kept)

    text = _MARKER.sub(replace, markdown)
    # A removed marker leaves a space before punctuation.
    return re.sub(r"[ \t]+([.,;:!?])", r"\1", text)


def says_not_stated(markdown: str) -> bool:
    return NOT_STATED in normalize(markdown)


def check_sources(
    parsed: ParsedAnswer, context: PageContext, max_sources: int
) -> tuple[str, list[dict], int]:
    """The cleaned answer with renumbered markers, its checked sources in the
    contract's shape, and how many quotes were dropped."""
    markdown = clean_markdown(parsed.markdown)
    used = {int(n) for group in _MARKER.findall(markdown) for n in group.split(",")}
    seen: set[int] = set()
    kept: list[tuple[int, QuoteMatch]] = []
    dropped = 0
    for raw in sorted(parsed.sources, key=lambda s: s.n):
        if raw.n in seen:
            continue
        seen.add(raw.n)
        match = find_quote(raw.quote, context.quotable_sources, raw.source)
        if match is None or raw.n not in used or len(kept) >= max_sources:
            dropped += 1
            continue
        kept.append((raw.n, match))

    mapping = {old: new for new, (old, _) in enumerate(kept, start=1)}
    markdown = renumber_markers(markdown, mapping)
    sources = [
        _source_payload(new, match) for new, (_, match) in enumerate(kept, start=1)
    ]
    return markdown, sources, dropped


def _source_payload(n: int, match: QuoteMatch) -> dict:
    source = match.source
    payload = {
        "n": n,
        "type": source.type,
        "label": source.label,
        "quote": match.wording,
        "target": source.target,
    }
    if source.type in ("review", "update") and source.author_name:
        payload["author_name"] = source.author_name
    return payload


# -- labels and follow-ups ----------------------------------------------------


def label_problem(label: str, context: PageContext, existing: list[str]) -> str | None:
    """Why ``label`` cannot be shown as a chip or follow-up, or ``None``."""
    text = (label or "").strip()
    if not text or "\n" in text:
        return "empty or multi-line"
    if not LABEL_MIN_CHARS <= len(text) <= LABEL_MAX_CHARS:
        return "length"
    if not text.endswith("?") or text.count("?") != 1:
        return "not one question"
    if _LABEL_FORBIDDEN.search(text):
        return "link, markup or symbol"
    letters = [c for c in text if c.isalpha()]
    if letters and sum(c.isascii() for c in letters) / len(letters) < 0.95:
        return "not English"

    lowered = normalize(text)
    if any(re.search(rf"\b{re.escape(word)}\b", lowered) for word in _BLOCKED):
        return "verdict or hype wording"

    page = _page_text(context)
    for number in _NUMBER.findall(lowered):
        if number.rstrip(".,") not in page:
            return "number not on the page"
    for name in _person_names(context):
        if re.search(rf"\b{re.escape(name)}\b", lowered):
            return "names a person"

    words = _content_words(lowered)
    if not words or not any(re.search(rf"\b{re.escape(w)}\b", page) for w in words):
        return "nothing from the page"
    for other in existing:
        other_words = _content_words(normalize(other))
        if normalize(other) == lowered or _similar(words, other_words):
            return "near-duplicate"
    return None


def valid_labels(
    labels: list[str], context: PageContext, existing: list[str], limit: int
) -> list[str]:
    """``labels`` that pass, in order, at most ``limit``, none a near-duplicate
    of ``existing`` or of each other."""
    accepted: list[str] = []
    for label in labels:
        if len(accepted) >= limit:
            break
        if label_problem(label, context, [*existing, *accepted]) is None:
            accepted.append(label.strip())
    return accepted


@dataclass(frozen=True)
class CandidateQuestion:
    question: str
    source: str | None


def parse_questions(raw: str) -> list[CandidateQuestion]:
    try:
        data = parse_json_response(raw or "")
    except ValueError:
        return []
    items = data.get("questions") if isinstance(data, dict) else None
    candidates = []
    for item in items or []:
        if isinstance(item, str):
            candidates.append(CandidateQuestion(item.strip(), None))
        elif isinstance(item, dict) and isinstance(item.get("q"), str):
            source = item.get("source")
            candidates.append(
                CandidateQuestion(
                    item["q"].strip(), source if isinstance(source, str) else None
                )
            )
    return candidates


def _page_text(context: PageContext) -> str:
    parts = [context.title, *(source.text for source in context.sources)]
    return normalize("\n".join(parts))


def _person_names(context: PageContext) -> set[str]:
    full_names = [*context.authors]
    full_names += [s.author_name for s in context.sources if s.author_name]
    names = set()
    for full_name in full_names:
        for part in normalize(full_name).split():
            if len(part) >= 3:
                names.add(part)
    return names


def _content_words(text: str) -> set[str]:
    return {
        word
        for word in _WORD.findall(text)
        if len(word) >= 4 and word not in _STOPWORDS
    }


def _similar(a: set[str], b: set[str]) -> bool:
    if not a or not b:
        return False
    return len(a & b) / len(a | b) >= 0.7
