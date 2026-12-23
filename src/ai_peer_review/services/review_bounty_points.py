"""
Key insight points on a review bounty, behind the editor flow setting.

- The Foundation or a moderator opens a review bounty with points picked
  from the key insights. After the first key insights the Foundation opens
  one by itself with every weakness (``auto_review_bounty``). The points go
  ``in_review`` and link to it, and the bounty's text lists them with their
  questions.
- A weakness a later run adds goes to review too: onto the open bounty, whose
  text then lists it, or ``needs_review`` when no bounty is open.
- One open review bounty per proposal.
- When the bounty expires or is cancelled, its points go back to
  ``needs_review`` and can go on the next bounty.
- An editor who accepts the AI's fix on a point in review takes it off the
  bounty; the bounty lists it as resolved.
"""

import json
from dataclasses import dataclass, field

from django.core.files.base import ContentFile
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from ai_peer_review.models import (
    KeyInsightInactiveReason,
    KeyInsightItemState,
    ProposalKeyInsightItem,
    ProposalReview,
)
from ai_peer_review.services.editor_flow import (
    QUESTION_MAX,
    editor_flow_enabled,
    editor_flow_off,
    require_flow,
)
from reputation.models import Bounty
from researchhub_comment.constants.rh_comment_content_types import (
    QUILL_EDITOR,
    TIPTAP,
)
from researchhub_comment.models import RhCommentModel

IDS_FIELD = "key_insight_item_ids"
QUESTIONS_FIELD = "key_insight_questions"
MAX_POINTS = 20
_LINKABLE = (KeyInsightItemState.CLEAR, KeyInsightItemState.NEEDS_REVIEW)


@dataclass
class BountyPoints:
    review: ProposalReview
    items: list[ProposalKeyInsightItem]
    questions: dict[int, str | None] = field(default_factory=dict)


def _error(message: str) -> ValidationError:
    return ValidationError({IDS_FIELD: message})


def _parse_ids(raw) -> list[int]:
    if not isinstance(raw, list) or not raw:
        raise _error("Must be a non-empty list of ids.")
    if len(raw) > MAX_POINTS:
        raise _error(f"At most {MAX_POINTS} points.")
    ids = []
    for value in raw:
        if isinstance(value, bool) or not isinstance(value, int):
            raise _error(f"Invalid id: {value!r}.")
        ids.append(value)
    return list(dict.fromkeys(ids))


def _parse_questions(raw, ids: list[int]) -> dict[int, str | None]:
    """Questions edited in the bounty form, by point id."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValidationError({QUESTIONS_FIELD: "Must be an object of id: text."})
    out: dict[int, str | None] = {}
    for key, value in raw.items():
        try:
            item_id = int(key)
        except TypeError, ValueError:
            raise ValidationError({QUESTIONS_FIELD: f"Invalid id: {key!r}."}) from None
        if item_id not in ids:
            raise ValidationError(
                {QUESTIONS_FIELD: f"Point {item_id} is not in {IDS_FIELD}."}
            )
        if value is not None and not isinstance(value, str):
            raise ValidationError({QUESTIONS_FIELD: "Each question must be text."})
        value = (value or "").strip()
        if len(value) > QUESTION_MAX:
            raise ValidationError(
                {QUESTIONS_FIELD: f"At most {QUESTION_MAX} characters each."}
            )
        out[item_id] = value or None
    return out


def open_review_bounty(unified_document_id: int) -> Bounty | None:
    """The proposal's open review bounty."""
    return (
        Bounty.objects.filter(
            unified_document_id=unified_document_id,
            bounty_type=Bounty.Type.REVIEW,
            parent__isnull=True,
            status=Bounty.OPEN,
        )
        .order_by("id")
        .first()
    )


def _load(raw_ids, raw_questions, review: ProposalReview | None) -> BountyPoints:
    """
    The points, locked, checked: one AI review, the setting on, each point
    active and ``clear`` or ``needs_review``.
    """
    ids = _parse_ids(raw_ids)
    questions = _parse_questions(raw_questions, ids)
    items = list(
        ProposalKeyInsightItem.objects.select_for_update()
        .select_related("key_insight__proposal_review")
        .filter(pk__in=ids)
        .order_by("id")
    )
    missing = sorted(set(ids) - {i.id for i in items})
    if missing:
        raise _error(f"Unknown points: {missing}.")
    reviews = {i.key_insight.proposal_review_id for i in items}
    if len(reviews) != 1:
        raise _error("All points must be from one proposal.")
    found = items[0].key_insight.proposal_review
    if review is not None and found.id != review.id:
        raise _error("The points are not on this proposal.")
    # One request per proposal at a time: two people opening a review bounty
    # at once would both see no open bounty and open two.
    ProposalReview.objects.select_for_update().filter(pk=found.id).first()
    require_flow(found)
    for item in items:
        if not item.is_active or item.state not in _LINKABLE:
            raise _error(f"Point {item.id} cannot go on a bounty ({item.state}).")
    return BountyPoints(review=found, items=items, questions=questions)


def _link(points: BountyPoints, bounty: Bounty, user) -> None:
    now = timezone.now()
    for item in points.items:
        item.bounty = bounty
        item.state = KeyInsightItemState.IN_REVIEW
        item.state_changed_by = user
        item.state_changed_at = now
        item.updated_date = now
        if item.id in points.questions:
            item.reviewer_question = points.questions[item.id]
    ProposalKeyInsightItem.objects.bulk_update(
        points.items,
        [
            "bounty",
            "state",
            "state_changed_by",
            "state_changed_at",
            "reviewer_question",
            "updated_date",
        ],
    )


POINTS_INTRO = "Reviewers are asked to check these points:"


def _point_lines(points: BountyPoints) -> list[tuple[str, str]]:
    """Each point's title and the question reviewers are asked, in order."""
    lines = []
    for item in points.items:
        question = points.questions.get(item.id, item.reviewer_question) or ""
        lines.append((item.label or item.description, question.strip()))
    return lines


def add_points_to_bounty_text(data: dict, points: BountyPoints | None) -> None:
    """
    Append the points and their questions to the bounty's text in ``data``
    (the request body that creates its comment), so every bounty card and
    list shows what reviewers are asked to check.
    """
    if points is None:
        return
    content = data.get("comment_content_json")
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            return
    lines = _point_lines(points)
    # The comment model defaults to Quill when the request leaves the type out.
    content_type = data.get("comment_content_type") or QUILL_EDITOR
    if content_type == TIPTAP:
        content = content if isinstance(content, dict) else {"type": "doc"}
        nodes = list(content.get("content") or [])
        nodes.append(_tiptap_paragraph([_tiptap_text(POINTS_INTRO)]))
        nodes.append(
            {
                "type": "bulletList",
                "content": [
                    {
                        "type": "listItem",
                        "content": [
                            _tiptap_paragraph(
                                [_tiptap_text(title, bold=True)]
                                + ([_tiptap_text(f": {question}")] if question else [])
                            )
                        ],
                    }
                    for title, question in lines
                ],
            }
        )
        data["comment_content_json"] = {**content, "type": "doc", "content": nodes}
    elif content_type == QUILL_EDITOR:
        content = content if isinstance(content, dict) else {}
        ops = list(content.get("ops") or [])
        if ops and not str(ops[-1].get("insert", "")).endswith("\n"):
            ops.append({"insert": "\n"})
        ops.append({"insert": f"{POINTS_INTRO}\n"})
        for title, question in lines:
            ops.append({"insert": title, "attributes": {"bold": True}})
            if question:
                ops.append({"insert": f": {question}"})
            ops.append({"insert": "\n", "attributes": {"list": "bullet"}})
        data["comment_content_json"] = {**content, "ops": ops}


def _without_points_list(content: dict, content_type: str) -> dict | None:
    """
    The bounty text up to its points list, which ``add_points_to_bounty_text``
    put at the end. None when the text has no points list.
    """
    if content_type == TIPTAP:
        nodes = list(content.get("content") or [])
        for i, node in enumerate(nodes):
            texts = [c.get("text", "") for c in node.get("content") or []]
            if node.get("type") == "paragraph" and "".join(texts) == POINTS_INTRO:
                return {**content, "content": nodes[:i]}
        return None
    ops = list(content.get("ops") or [])
    for i, op in enumerate(ops):
        if op.get("insert") == f"{POINTS_INTRO}\n":
            return {**content, "ops": ops[:i]}
    return None


def list_open_points_in_bounty_text(bounty_id: int) -> bool:
    """
    Rewrite a review bounty's points list to the points still in review, so
    reviewers who come later are not asked about points the author's update
    resolved. The bounty card lists those as resolved. With no point left,
    the list goes; it comes back when a point does. The comment keeps its
    dates, so it does not show as edited. False when nothing changed.
    """
    bounty = Bounty.objects.filter(pk=bounty_id).first()
    if bounty is None or bounty.bounty_type != Bounty.Type.REVIEW:
        return False
    comment = bounty.item
    if not isinstance(comment, RhCommentModel):
        return False
    content = comment.comment_content_json
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            return False
    if not isinstance(content, dict):
        return False
    content_type = comment.comment_content_type or QUILL_EDITOR
    if content_type not in (TIPTAP, QUILL_EDITOR):
        return False
    base = _without_points_list(content, content_type)
    items = list(
        ProposalKeyInsightItem.objects.filter(
            bounty_id=bounty.id, state=KeyInsightItemState.IN_REVIEW
        )
        .select_related("key_insight__proposal_review")
        .order_by("order", "id")
    )
    if base is None:
        if not items:
            return False
        base = content
    data = {"comment_content_type": content_type, "comment_content_json": base}
    if items:
        add_points_to_bounty_text(
            data, BountyPoints(review=items[0].key_insight.proposal_review, items=items)
        )
    new_content = data["comment_content_json"]
    if new_content == content:
        return False
    # The stored text file is written without saving the comment, and both
    # fields go in with update(), which leaves updated_date alone: the bounty
    # is not shown as edited. (update_comment_content() saves the comment.)
    thread = comment.thread
    comment.comment_content_src.save(
        f"RH-THREAD-{thread.id}-COMMENT-{comment.id}-user-{comment.created_by_id}.txt",
        ContentFile(json.dumps(new_content).encode("utf8")),
        save=False,
    )
    RhCommentModel.objects.filter(pk=comment.pk).update(
        comment_content_json=new_content,
        comment_content_src=comment.comment_content_src.name,
    )
    comment.comment_content_json = new_content
    return True


def _tiptap_text(text: str, bold: bool = False) -> dict:
    node = {"type": "text", "text": text}
    if bold:
        node["marks"] = [{"type": "bold"}]
    return node


def _tiptap_paragraph(children: list[dict]) -> dict:
    return {"type": "paragraph", "content": children}


def prepare_new_bounty_points(
    raw_ids, raw_questions, bounty_type
) -> BountyPoints | None:
    """
    Check the points sent with a new bounty, before anything is created.
    None when no points were sent: the bounty is created exactly as before.
    Call inside the bounty's transaction.
    """
    if raw_ids is None:
        return None
    if bounty_type != Bounty.Type.REVIEW:
        raise _error("Points go only on a review bounty.")
    points = _load(raw_ids, raw_questions, review=None)
    if open_review_bounty(points.review.unified_document_id) is not None:
        raise _error("A review bounty is already open on this proposal.")
    return points


def send_new_points_to_review(
    review: ProposalReview, item_ids: list[int]
) -> int | None:
    """
    Put weaknesses a later run added in review: on the proposal's open review
    bounty, so reviewers who come next answer them, or ``needs_review`` for
    the next bounty when none is open. The id of the bounty they joined, whose
    text must then list them; None otherwise.
    """
    items = list(
        ProposalKeyInsightItem.objects.select_for_update()
        .filter(
            pk__in=item_ids,
            key_insight__proposal_review=review,
            state=KeyInsightItemState.CLEAR,
            inactive_reason="",
        )
        .order_by("order", "id")
    )
    if not items:
        return None
    bounty = open_review_bounty(review.unified_document_id)
    if bounty is not None:
        _link(BountyPoints(review=review, items=items), bounty, None)
        return bounty.id
    now = timezone.now()
    for item in items:
        item.state = KeyInsightItemState.NEEDS_REVIEW
        item.state_changed_by = None
        item.state_changed_at = now
        item.updated_date = now
    ProposalKeyInsightItem.objects.bulk_update(
        items, ["state", "state_changed_by", "state_changed_at", "updated_date"]
    )
    return None


def link_new_bounty_points(points: BountyPoints | None, bounty: Bounty, user) -> None:
    """Link the checked points to the bounty just created."""
    if points is None:
        return
    if (
        bounty.parent_id is not None
        or bounty.unified_document_id != points.review.unified_document_id
    ):
        raise _error("The points are not on this bounty's proposal.")
    _link(points, bounty, user)


def return_points_of_closed_bounty(bounty: Bounty) -> int:
    """
    An expired or cancelled review bounty gives its points back to the
    editor as ``needs_review``, without the bounty link.
    """
    now = timezone.now()
    return ProposalKeyInsightItem.objects.filter(
        bounty_id=bounty.id, state=KeyInsightItemState.IN_REVIEW
    ).update(
        state=KeyInsightItemState.NEEDS_REVIEW,
        bounty=None,
        state_changed_by=None,
        state_changed_at=now,
        updated_date=now,
    )


def resolved_points_of_bounty(bounty: Bounty) -> list[dict]:
    """
    Points listed in a review bounty's text that the author's update resolved
    while the bounty was open: an editor accepted the AI's fix, which took
    them off the bounty. No query while the setting is off everywhere.
    """
    if bounty.bounty_type != Bounty.Type.REVIEW or editor_flow_off():
        return []
    items = list(
        ProposalKeyInsightItem.objects.filter(
            bounty_id=bounty.id,
            inactive_reason=KeyInsightInactiveReason.RESOLVED,
            state=KeyInsightItemState.CLEAR,
        )
        .select_related("key_insight__proposal_review")
        .order_by("id")
    )
    if not items or not editor_flow_enabled(items[0].key_insight.proposal_review):
        return []
    return [{"id": item.id, "label": item.label or item.description} for item in items]
