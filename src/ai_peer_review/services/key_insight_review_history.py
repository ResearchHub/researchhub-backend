"""
Human reviews and retired points as dated history for a key insights run, so
the model can tell a current problem from one the author fixed later.
"""

from collections.abc import Iterable
from datetime import datetime

from ai_peer_review.models import (
    KeyInsightInactiveReason,
    KeyInsightItemState,
    KeyInsightVerdict,
    ProposalKeyInsightItem,
)
from ai_peer_review.services.key_insight_answers import (
    parse_answers,
    text_outside_answers,
)

VERDICT_TEXT = {
    KeyInsightVerdict.AGREE: "Valid",
    KeyInsightVerdict.PARTLY: "Partly valid",
    KeyInsightVerdict.DISAGREE: "Not valid",
}


def _on(date: datetime | None) -> str:
    return f" on {date:%Y-%m-%d}" if date else ""


def point_history(item: ProposalKeyInsightItem) -> str:
    """Why and when the point left the list; empty for an active point."""
    if item.state == KeyInsightItemState.REMOVED:
        return f"removed by an editor{_on(item.state_changed_at)}"
    if item.inactive_reason == KeyInsightInactiveReason.RESOLVED:
        return f"fixed in the proposal{_on(item.inactive_at)}"
    if item.inactive_reason:
        return f"no longer applies{_on(item.inactive_at)}"
    return ""


def retired_points_history_text(items: Iterable[ProposalKeyInsightItem]) -> str:
    return "\n".join(
        f"- {item.item_type}: {item.label} ({point_history(item)})" for item in items
    )


def review_header(
    index: int, score: float | None, posted: datetime, changed_at: datetime | None
) -> str:
    details = [f"posted {posted:%Y-%m-%d}"]
    if score:
        details.insert(0, f"score {score:g}/5")
    if changed_at and posted < changed_at:
        details.append("before the latest proposal update was checked")
    return f"Reviewer {index} ({', '.join(details)}):"


def review_body(comment, items: dict[int, ProposalKeyInsightItem]) -> str:
    answers = parse_answers(comment.comment_content_json)
    if not answers:
        return (comment.plain_text or "").strip()
    lines = []
    for answer in answers:
        verdict = VERDICT_TEXT.get(answer.verdict)
        item = items.get(answer.item_id)
        if not (verdict or answer.note):
            continue
        # A proposal in several RFPs has points this run does not know.
        name = f'{item.item_type} "{item.label}"' if item else f'"{answer.title}"'
        line = f"- {name}: {verdict or 'no verdict'}"
        history = point_history(item) if item else ""
        if history:
            line += f" [{history}]"
        if answer.note:
            line += f"\n  Note: {answer.note}"
        lines.append(line)
    other = text_outside_answers(comment.comment_content_json)
    if other:
        lines.append(other)
    return "\n".join(lines)
