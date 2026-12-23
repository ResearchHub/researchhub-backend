"""
Reviewers' answers on key insight points, read from the saved review.

A review written for a bounty with points has one requested block per
point: a ``sectionHeader`` node with ``keyInsightItemId`` and ``verdict``
attributes, followed by the reviewer's note up to the next section
header. The server builds the answers (``KeyInsightCheck``) from the
comment on create and on edit, so there is no separate request and the
answers cannot drift from the review.
"""

import json
from dataclasses import dataclass

from rest_framework.exceptions import PermissionDenied, ValidationError

from ai_peer_review.models import (
    KeyInsightCheck,
    KeyInsightItemState,
    KeyInsightVerdict,
    ProposalKeyInsightItem,
)
from ai_peer_review.services.editor_flow import require_flow
from reputation.models import Bounty
from researchhub_comment.constants.rh_comment_thread_types import COMMUNITY_REVIEW

SECTION_HEADER = "sectionHeader"
ITEM_ATTR = "keyInsightItemId"
VERDICT_ATTR = "verdict"
NOTE_MAX = 20000
FIELD = "key_insight_answers"
UNDECIDED_STATES = (KeyInsightItemState.IN_REVIEW, KeyInsightItemState.REMOVED)


@dataclass
class Answer:
    item_id: int
    verdict: str
    note: str
    title: str = ""


def _doc(content_json):
    if isinstance(content_json, str):
        try:
            content_json = json.loads(content_json)
        except ValueError:
            return None
    return content_json if isinstance(content_json, dict) else None


def _text(node) -> str:
    if isinstance(node, dict):
        if node.get("type") == "text":
            return node.get("text") or ""
        if node.get("type") == "hardBreak":
            return "\n"
        return "".join(_text(child) for child in node.get("content") or [])
    return ""


def _item_id(node) -> int | None:
    if not isinstance(node, dict) or node.get("type") != SECTION_HEADER:
        return None
    value = (node.get("attrs") or {}).get(ITEM_ATTR)
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def has_answer_blocks(content_json) -> bool:
    """Cheap check, no queries: does the review hold any requested block?"""
    doc = _doc(content_json)
    if doc is None:
        return False
    return any(_item_id(node) is not None for node in doc.get("content") or [])


def parse_answers(content_json) -> list[Answer]:
    """
    One answer per requested block: its point, its verdict, and the text
    below it up to the next section header (paragraphs kept apart).
    """
    doc = _doc(content_json)
    if doc is None:
        return []
    answers: list[Answer] = []
    current: Answer | None = None
    paragraphs: list[str] = []
    for node in doc.get("content") or []:
        if isinstance(node, dict) and node.get("type") == SECTION_HEADER:
            if current is not None:
                current.note = "\n\n".join(p for p in paragraphs if p)
                answers.append(current)
            current = None
            paragraphs = []
            item_id = _item_id(node)
            if item_id is not None:
                attrs = node.get("attrs") or {}
                current = Answer(
                    item_id=item_id,
                    verdict=attrs.get(VERDICT_ATTR) or "",
                    note="",
                    title=str(attrs.get("title") or ""),
                )
            continue
        if current is not None:
            paragraphs.append(_text(node).strip())
    if current is not None:
        current.note = "\n\n".join(p for p in paragraphs if p)
        answers.append(current)
    return answers


def text_outside_answers(content_json) -> str:
    doc = _doc(content_json)
    if doc is None:
        return ""
    parts: list[str] = []
    in_answer = False
    for node in doc.get("content") or []:
        if isinstance(node, dict) and node.get("type") == SECTION_HEADER:
            in_answer = _item_id(node) is not None
            if not in_answer:
                parts.append(str((node.get("attrs") or {}).get("title") or ""))
        elif not in_answer:
            parts.append(_text(node).strip())
    return "\n\n".join(part for part in parts if part)


def _error(message: str) -> ValidationError:
    return ValidationError({FIELD: message})


def _is_proposal_author(user, unified_document) -> bool:
    post = unified_document.posts.order_by("id").first()
    if post is None:
        return False
    return (
        post.created_by_id == user.id or post.authors.filter(user_id=user.id).exists()
    )


def sync_review_answers(comment, *, created: bool) -> None:
    """
    Save the answers in a review comment. Call inside the comment's
    transaction: a ValidationError or PermissionDenied rolls the comment back.

    - No requested block on a new comment: nothing to do, no query.
    - No requested block on an edited review: its answers on points still in
      review are dropped (the reviewer took them out).
    - Answers on points already decided are never changed.
    """
    if not has_answer_blocks(comment.comment_content_json):
        if not created and comment.comment_type == COMMUNITY_REVIEW:
            KeyInsightCheck.objects.filter(
                comment=comment, item__state__in=UNDECIDED_STATES
            ).delete()
        return

    answers = parse_answers(comment.comment_content_json)
    if comment.comment_type != COMMUNITY_REVIEW or comment.parent_id is not None:
        raise _error("Answers on points go only in a review.")
    if comment.is_removed:
        raise _error("The review is removed.")
    ids = [a.item_id for a in answers]
    if len(set(ids)) != len(ids):
        raise _error("Each point can be answered once.")

    items = list(
        ProposalKeyInsightItem.objects.select_for_update(of=("self",))
        .select_related("key_insight__proposal_review", "bounty")
        .filter(pk__in=ids)
    )
    by_id = {item.id: item for item in items}
    missing = sorted(set(ids) - set(by_id))
    if missing:
        raise _error(f"Unknown points: {missing}.")
    reviews = {item.key_insight.proposal_review_id for item in items}
    if len(reviews) != 1:
        raise _error("All points must be from one proposal.")
    review = items[0].key_insight.proposal_review
    require_flow(review)
    unified_document = comment.unified_document
    if review.unified_document_id != unified_document.id:
        raise _error("The points are not on this proposal.")
    if _is_proposal_author(comment.created_by, unified_document):
        raise PermissionDenied("The proposal's authors cannot answer its points.")

    # Points already decided keep their answers; only points in review count.
    # A block with no verdict and no note is a skipped point.
    open_answers = [
        a
        for a in answers
        if by_id[a.item_id].state == KeyInsightItemState.IN_REVIEW
        and (a.verdict or a.note)
    ]
    in_review = [
        a for a in answers if by_id[a.item_id].state == KeyInsightItemState.IN_REVIEW
    ]
    if in_review and not open_answers:
        raise _error("Answer at least one point.")
    bounties = {by_id[a.item_id].bounty_id for a in open_answers}
    if len(bounties) > 1 or None in bounties:
        raise _error("The points must be on one review bounty.")
    if open_answers:
        bounty = by_id[open_answers[0].item_id].bounty
        if bounty.status not in (Bounty.OPEN, Bounty.ASSESSMENT):
            raise _error("The review bounty is closed.")
    removed_ids = set(
        KeyInsightCheck.objects.filter(
            comment=comment, item__state=KeyInsightItemState.REMOVED
        ).values_list("item_id", flat=True)
    )
    answers_to_save = open_answers + [
        a for a in answers if a.item_id in removed_ids and (a.verdict or a.note)
    ]
    for answer in answers_to_save:
        if answer.verdict not in KeyInsightVerdict.values:
            raise _error(f"Point {answer.item_id}: pick Valid, Partly or Not valid.")
        if not answer.note and answer.verdict != KeyInsightVerdict.AGREE:
            raise _error(f"Point {answer.item_id}: write a note.")
        if len(answer.note) > NOTE_MAX:
            raise _error(f"Point {answer.item_id}: at most {NOTE_MAX} characters.")

    keep = {a.item_id for a in answers_to_save}
    KeyInsightCheck.objects.filter(
        comment=comment, item__state__in=UNDECIDED_STATES
    ).exclude(item_id__in=keep).delete()
    for answer in answers_to_save:
        KeyInsightCheck.objects.update_or_create(
            item_id=answer.item_id,
            comment=comment,
            defaults={
                "user": comment.created_by,
                "verdict": answer.verdict,
                "note": answer.note,
                "summary": None,
            },
        )


def drop_answers_of_removed_review(comment) -> int:
    """A removed review no longer answers points that are not decided."""
    deleted, _ = KeyInsightCheck.objects.filter(
        comment=comment, item__state__in=UNDECIDED_STATES
    ).delete()
    return deleted
