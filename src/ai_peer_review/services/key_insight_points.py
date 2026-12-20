"""
Stable key insight points: how one key-insights run changes the points.

A run gets the active points with their ids and answers keep, update or
retire for each one, plus new points. Nothing is deleted:

- Only an open point (``clear``, no reviewer answers) can be reworded.
- The AI retires open points. A weakness in review, waiting for review or
  confirmed that the AI finds fixed is resolved without an editor, with a
  ``fix_note`` quoting the fix: a point in review leaves its bounty and goes
  back to ``clear``; a confirmed one stays ``confirmed``. Otherwise, for a
  point a person acted on, a retire sets ``fix_suggested_at`` and the editor
  decides.
- At most ``MAX_ACTIVE_PER_TYPE`` active strengths and weaknesses; new points
  beyond that are dropped.
- Only the first run fills the list. A later run adds a point only when the
  proposal update introduced it, or, for a weakness, when it is urgent
  (``filter_new_points``). Points added after an update are marked
  ``new_in_update``, which the next update clears. A resolved weakness
  leaves its spot empty.
"""

import difflib
import html
import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ai_peer_review.models import (
    KeyInsightInactiveReason,
    KeyInsightItemState,
    KeyInsightItemType,
    ProposalKeyInsight,
    ProposalKeyInsightItem,
)

logger = logging.getLogger(__name__)

MAX_ACTIVE_PER_TYPE = 5
FACT_LABELS = ("Runs", "Tests")
FACT_VALUE_MAX = 24
LABEL_MAX = 200
SECTION_MAX = 128
QUESTION_MAX = 1000
SUMMARY_SENTENCE_MAX = 400
AI_NOTE_MAX = 400
FIX_NOTE_MAX = 400

KEEP = "keep"
UPDATE = "update"
RETIRE = "retire"

# Why a later run adds a point.
INTRODUCED = "introduced"
URGENT = "urgent"
# Weaknesses the AI resolves by itself when an update fixes them, with a
# quote: all but those reviewers did not confirm, which an editor decides.
AUTO_RESOLVE_STATES = (
    KeyInsightItemState.NEEDS_REVIEW,
    KeyInsightItemState.IN_REVIEW,
    KeyInsightItemState.CONFIRMED,
)
CHANGES_MAX = 20000

_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_BOLD_LINE_RE = re.compile(r"^\s*(?:\*\*|__)(.+?)(?:\*\*|__)\s*:?\s*$")
_HTML_HEADING_RE = re.compile(
    r"<h[1-6][^>]*>(.*?)</h[1-6]\s*>", re.IGNORECASE | re.DOTALL
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WORD_RE = re.compile(r"[a-z0-9]+")


@dataclass
class PointText:
    label: str
    description: str
    section: str | None
    reviewer_question: str | None
    # A later run's reason for a new point: "introduced" or "urgent".
    why: str | None = None


@dataclass
class RunStats:
    """How the weaknesses changed in one run."""

    resolved: int = 0
    new: int = 0
    open: int = 0
    # Bounties whose points in review this run resolved: their text is
    # rewritten to list only the points still open.
    resolved_bounty_ids: set[int] = field(default_factory=set)


@dataclass
class RunOutput:
    summary_first: str = ""
    summary_second: str = ""
    facts: list[dict[str, str]] = field(default_factory=list)
    updates: dict[int, PointText] = field(default_factory=dict)
    retires: dict[int, str] = field(default_factory=dict)
    notes: dict[int, str] = field(default_factory=dict)
    # Why a retired locked point looks fixed, with a quote, for the editor.
    fix_notes: dict[int, str] = field(default_factory=dict)
    new_strengths: list[PointText] = field(default_factory=list)
    new_weaknesses: list[PointText] = field(default_factory=list)

    @property
    def tldr(self) -> str:
        return " ".join(s for s in (self.summary_first, self.summary_second) if s)


# Proposal headings and sections


def proposal_headings(markdown: str) -> list[str]:
    """
    Headings of the proposal text. Proposals published from the editor are
    stored as HTML (``<h2>``), older ones as markdown (``##`` or a whole line
    in bold); both are read.
    """
    headings: list[str] = []
    for inner in _HTML_HEADING_RE.findall(markdown or ""):
        heading = " ".join(_HTML_TAG_RE.sub(" ", inner).split())
        if heading:
            headings.append(html.unescape(heading))
    for line in (markdown or "").splitlines():
        match = _HEADING_RE.match(line) or _BOLD_LINE_RE.match(line)
        if match:
            heading = match.group(1).strip().strip("*_ ").strip()
            if heading:
                headings.append(heading)
    return headings


def _words(text: str) -> str:
    return " ".join(_WORD_RE.findall(text.lower()))


def match_section(section: object, headings: Sequence[str]) -> str | None:
    """
    The model's ``section`` when it matches one of the proposal's headings
    ("Methods" matches "2. Methods and Design"), otherwise None.
    """
    if not isinstance(section, str):
        return None
    wanted = _words(section)
    if not wanted:
        return None
    padded = f" {wanted} "
    for heading in headings:
        if padded in f" {_words(heading)} ":
            return section.strip()[:SECTION_MAX]
    return None


# Parsing the model's answer


def _text(row: dict, key: str, limit: int) -> str:
    value = row.get(key)
    return value.strip()[:limit] if isinstance(value, str) else ""


def _point_text(row: object, headings: Sequence[str]) -> PointText | None:
    if not isinstance(row, dict):
        return None
    label = _text(row, "label", LABEL_MAX)
    if not label:
        return None
    return PointText(
        label=label,
        description=_text(row, "description", 2000),
        section=match_section(row.get("section"), headings),
        reviewer_question=_text(row, "reviewer_question", QUESTION_MAX) or None,
        why=row.get("why") if row.get("why") in (INTRODUCED, URGENT) else None,
    )


def parse_facts(raw: object) -> list[dict[str, str]]:
    """Runs and Tests only, each once, with a value of at most 24 characters."""
    by_label: dict[str, str] = {}
    if isinstance(raw, list):
        for row in raw:
            if not isinstance(row, dict):
                continue
            label = row.get("label")
            value = row.get("value")
            if not isinstance(label, str) or not isinstance(value, str):
                continue
            label = label.strip().title()
            value = value.strip()
            if label in FACT_LABELS and value and len(value) <= FACT_VALUE_MAX:
                by_label.setdefault(label, value)
    return [
        {"label": lbl, "value": by_label[lbl]} for lbl in FACT_LABELS if lbl in by_label
    ]


def _id(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def parse_run_output(data: dict[str, Any], headings: Sequence[str]) -> RunOutput:
    out = RunOutput(
        summary_first=_text(data, "summary_first", SUMMARY_SENTENCE_MAX),
        summary_second=_text(data, "summary_second", SUMMARY_SENTENCE_MAX),
        facts=parse_facts(data.get("facts")),
    )
    if not out.summary_first:
        # An answer in the old shape: keep its summary as one block.
        out.summary_first = _text(data, "tldr", 2 * SUMMARY_SENTENCE_MAX)

    current = data.get("current")
    for row in current if isinstance(current, list) else []:
        if not isinstance(row, dict):
            continue
        item_id = _id(row.get("id"))
        action = row.get("action")
        if item_id is None:
            continue
        note = _text(row, "ai_note", AI_NOTE_MAX)
        if note:
            out.notes[item_id] = note
        if action == UPDATE:
            text = _point_text(row, headings)
            if text is not None:
                out.updates[item_id] = text
        elif action == RETIRE:
            reason = row.get("reason")
            out.retires[item_id] = (
                reason
                if reason in KeyInsightInactiveReason.values
                else KeyInsightInactiveReason.OUTDATED
            )
            fix_note = _text(row, "fix_note", FIX_NOTE_MAX)
            if fix_note:
                out.fix_notes[item_id] = fix_note

    new_keys = (
        ("new_strengths", out.new_strengths),
        ("new_weaknesses", out.new_weaknesses),
    )
    if not any(k in data for k in ("current", "new_strengths", "new_weaknesses")) and (
        "strengths" in data or "weaknesses" in data
    ):
        # An answer in the old shape: its points become new points, within
        # the same limits, so an empty proposal still gets its list.
        logger.warning("Key insights answer in the old shape; reading it as new")
        new_keys = (
            ("strengths", out.new_strengths),
            ("weaknesses", out.new_weaknesses),
        )

    for key, target in new_keys:
        rows = data.get(key)
        for row in rows if isinstance(rows, list) else []:
            text = _point_text(row, headings)
            if text is not None:
                target.append(text)
    return out


# New points after the first run


def filter_new_points(output: RunOutput, *, first_run: bool, is_update: bool) -> None:
    """
    Keep the new points a run may add. The first run adds any. A later run
    adds a point only when the proposal update introduced it, and a weakness
    also when it is urgent, so a resolved weakness is not replaced by the
    next one that was there from the start.
    """
    if first_run:
        return
    output.new_strengths = [
        t for t in output.new_strengths if is_update and t.why == INTRODUCED
    ]
    output.new_weaknesses = [
        t
        for t in output.new_weaknesses
        if t.why == URGENT or (is_update and t.why == INTRODUCED)
    ]


def proposal_changes_text(previous: str | None, current: str) -> str:
    """
    For the prompt: what changed in the proposal since the last run, as a
    diff. Empty when there was no earlier run with saved text.
    """
    if previous is None:
        return ""
    if previous == current:
        return "The proposal text has not changed since the last check."
    diff = "\n".join(
        difflib.unified_diff(
            previous.splitlines(),
            current.splitlines(),
            "before",
            "after",
            n=1,
            lineterm="",
        )
    )
    if len(diff) > CHANGES_MAX:
        diff = diff[:CHANGES_MAX] + "\n[TRUNCATED FOR LENGTH]"
    return diff


# The points sent to the model


DECIDED_STATES = (KeyInsightItemState.CONFIRMED, KeyInsightItemState.NOT_CONFIRMED)


def is_open(item: ProposalKeyInsightItem) -> bool:
    """Nobody acted on the point yet, so the AI may reword or retire it."""
    return item.state == KeyInsightItemState.CLEAR and not item.checks.all()


def current_points_prompt_text(items: Iterable[ProposalKeyInsightItem]) -> str:
    lines = []
    for item in items:
        if item.state in DECIDED_STATES:
            lock = f"decided ({item.state.replace('_', ' ')})"
        elif not is_open(item):
            lock = "locked"
        elif not item.reviewer_question:
            # Written before points had a question and a section.
            lock = "open, needs update"
        else:
            lock = "open"
        line = (
            f"- id {item.id}, {item.item_type}, {lock}: {item.label} - "
            f"{item.description}"
        )
        if item.section:
            line += f" | section: {item.section}"
        if item.reviewer_question:
            line += f" | question: {item.reviewer_question}"
        lines.append(line)
    return "\n".join(lines)


def retired_points_prompt_text(items: Iterable[ProposalKeyInsightItem]) -> str:
    return "\n".join(f"- {item.item_type}: {item.label}" for item in items)


# Applying the answer


def _set_text(item: ProposalKeyInsightItem, text: PointText) -> None:
    item.label = text.label
    item.description = text.description
    item.section = text.section
    item.reviewer_question = text.reviewer_question


def apply_run_output(
    key_insight: ProposalKeyInsight,
    output: RunOutput,
    now: datetime,
    *,
    new_in_update: bool = False,
) -> RunStats:
    """
    Update, retire and add points from one run. Call inside the run's
    transaction, after the key insights row is saved. ``new_in_update`` marks
    the points added, because the run followed a proposal update.
    """
    stats = RunStats()
    items = list(key_insight.items.prefetch_related("checks"))
    active = [item for item in items if item.is_active]
    changed: list[ProposalKeyInsightItem] = []
    if new_in_update:
        # "New in this update" marks only the latest update's points.
        for item in items:
            if item.new_in_update:
                item.new_in_update = False
                changed.append(item)
    new_labels = {
        (KeyInsightItemType.STRENGTH, _words(t.label)) for t in output.new_strengths
    } | {(KeyInsightItemType.WEAKNESS, _words(t.label)) for t in output.new_weaknesses}

    for item in active:
        note = output.notes.get(item.id)
        if note and item.state in DECIDED_STATES and note != item.ai_note:
            # A decided point's text never changes; the AI adds a note.
            item.ai_note = note
            changed.append(item)
        reason = output.retires.get(item.id)
        if (item.item_type, _words(item.label)) in new_labels:
            # Retired and added back as new in the same answer: keep the
            # point and its id; the new copy is skipped as a duplicate.
            reason = None
        if reason is not None:
            if item.item_type == KeyInsightItemType.STRENGTH:
                reason = KeyInsightInactiveReason.OUTDATED
            fix_note = output.fix_notes.get(item.id, "")
            if is_open(item):
                if (
                    item.item_type == KeyInsightItemType.WEAKNESS
                    and reason == KeyInsightInactiveReason.RESOLVED
                ):
                    stats.resolved += 1
                item.inactive_reason = reason
                item.inactive_at = now
                changed.append(item)
            elif (
                item.state in AUTO_RESOLVE_STATES
                and item.item_type == KeyInsightItemType.WEAKNESS
                and reason == KeyInsightInactiveReason.RESOLVED
                and fix_note
            ):
                # The update fixes a weakness that reviewers confirmed or
                # have not decided yet: it resolves now, with the AI's quote,
                # and frees its spot. A point in review leaves its bounty as
                # when an editor accepts a fix; an editor can restore it.
                stats.resolved += 1
                item.inactive_reason = reason
                item.inactive_at = now
                item.fix_note = fix_note
                item.fix_suggested_at = None
                if item.state != KeyInsightItemState.CONFIRMED:
                    item.state = KeyInsightItemState.CLEAR
                    item.state_changed_by = None
                    item.state_changed_at = now
                    if item.bounty_id is not None:
                        stats.resolved_bounty_ids.add(item.bounty_id)
                changed.append(item)
            elif item.state == KeyInsightItemState.CONFIRMED:
                # Without a quote, a confirmed weakness stays as it is.
                pass
            elif item.fix_suggested_at is None:
                item.fix_suggested_at = now
                item.fix_note = fix_note
                changed.append(item)
            continue
        text = output.updates.get(item.id)
        if text is not None and is_open(item):
            _set_text(item, text)
            changed.append(item)

    changed = list({item.id: item for item in changed}.values())
    if changed:
        for item in changed:
            item.updated_date = now
        ProposalKeyInsightItem.objects.bulk_update(
            changed,
            [
                "label",
                "description",
                "section",
                "reviewer_question",
                "state",
                "state_changed_by",
                "state_changed_at",
                "new_in_update",
                "inactive_reason",
                "inactive_at",
                "fix_suggested_at",
                "fix_note",
                "ai_note",
                "updated_date",
            ],
        )

    new_items: list[ProposalKeyInsightItem] = []
    for item_type, rows in (
        (KeyInsightItemType.STRENGTH, output.new_strengths),
        (KeyInsightItemType.WEAKNESS, output.new_weaknesses),
    ):
        same_type = [item for item in items if item.item_type == item_type]
        still_active = [item for item in same_type if item.is_active]
        room = MAX_ACTIVE_PER_TYPE - len(still_active)
        taken = {_words(item.label) for item in still_active}
        order = max((item.order for item in same_type), default=-1) + 1
        for text in rows:
            if room <= 0:
                break
            if _words(text.label) in taken:
                continue
            new_item = ProposalKeyInsightItem(
                key_insight=key_insight,
                item_type=item_type,
                order=order,
                new_in_update=new_in_update,
            )
            if item_type == KeyInsightItemType.WEAKNESS:
                stats.new += 1
            _set_text(new_item, text)
            new_items.append(new_item)
            taken.add(_words(text.label))
            order += 1
            room -= 1
    if new_items:
        ProposalKeyInsightItem.objects.bulk_create(new_items)
    stats.open = (
        sum(
            1
            for item in active
            if item.item_type == KeyInsightItemType.WEAKNESS and item.is_active
        )
        + stats.new
    )
    return stats
