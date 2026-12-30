"""What recruiters tell the team about Scientist Finder (``RecruitingFeedback``).

Two kinds, both for the team to read and nothing else: the agent never sees
them and no list changes.

- **About a person** on a search's list: a verdict (good fit or not), a
  comment, or both. One per person and search; saving again replaces it, and
  saving neither clears it. Only a person the owner may see can be given
  feedback (``limit``, as for the other person routes). The list sends each
  person's feedback back as their ``feedback``.
- **A note** about a search, or about the tool when no search is named. Each
  one sent is kept.

Every row keeps what the recruiter was looking at (``context``), since a list
changes after the feedback is given.
"""

from research_ai.models import AgentConversation, RecruitingFeedback
from research_ai.services.recruiting_chat.list_service import (
    RecruitingListService,
    author_id,
)

MAX_COMMENT_LENGTH = 2000
_VERDICTS = frozenset(RecruitingFeedback.Verdict.values)
_PERSON_CONTEXT_KEYS = ("name", "institution", "country", "sector", "rank", "reason")


class FeedbackError(Exception):
    """Feedback the API does not accept; ``errors`` is keyed by field."""

    def __init__(self, errors: dict[str, list[str]]):
        super().__init__(str(errors))
        self.errors = errors


class PersonNotListedError(Exception):
    """The person is not on the list, or not among those the owner may see."""


def _comment(data: dict, errors: dict) -> str:
    value = data.get("comment")
    if value is None:
        return ""
    if not isinstance(value, str):
        errors["comment"] = ["Must be text."]
        return ""
    comment = value.strip()
    if len(comment) > MAX_COMMENT_LENGTH:
        errors["comment"] = [f"Keep it under {MAX_COMMENT_LENGTH} characters."]
    return comment


def _verdict(data: dict, errors: dict) -> str:
    value = data.get("verdict")
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or value not in _VERDICTS:
        errors["verdict"] = [f"Must be one of: {', '.join(sorted(_VERDICTS))}."]
        return ""
    return value


def _representation(feedback: RecruitingFeedback) -> dict:
    return {
        "verdict": feedback.verdict,
        "comment": feedback.comment,
        "updated_date": feedback.updated_date,
    }


class RecruitingFeedbackService:
    """Saves and reads feedback; ``list_service`` is injectable."""

    def __init__(self, *, list_service: RecruitingListService | None = None):
        self.lists = RecruitingListService() if list_service is None else list_service

    def for_people(self, conversation: AgentConversation) -> dict[str, dict]:
        """The feedback given on the search's people, by OpenAlex id."""
        rows = RecruitingFeedback.objects.filter(conversation=conversation).exclude(
            openalex_id=""
        )
        return {row.openalex_id: _representation(row) for row in rows}

    def set_person_feedback(
        self,
        conversation: AgentConversation,
        openalex_id: str,
        data: object,
        *,
        limit: int | None = None,
    ) -> dict | None:
        """Save the owner's feedback on one listed person; ``None`` once cleared.

        Raises ``FeedbackError`` for a body it does not accept and
        ``PersonNotListedError`` for a person not shown, or below ``limit``.
        """
        errors: dict[str, list[str]] = {}
        if not isinstance(data, dict):
            raise FeedbackError({"detail": ["Expected an object."]})
        verdict = _verdict(data, errors)
        comment = _comment(data, errors)
        if errors:
            raise FeedbackError(errors)
        person = self.lists.person(conversation, openalex_id)
        if person is None or (limit is not None and person["rank"] > limit):
            raise PersonNotListedError(openalex_id)
        key = {"conversation": conversation, "openalex_id": author_id(openalex_id)}
        if not verdict and not comment:
            RecruitingFeedback.objects.filter(**key).delete()
            return None
        context = {
            **{name: person.get(name) for name in _PERSON_CONTEXT_KEYS},
            "list_version": self.lists.summary(conversation)["version"],
        }
        feedback, _ = RecruitingFeedback.objects.update_or_create(
            **key,
            defaults={
                "user": conversation.user,
                "verdict": verdict,
                "comment": comment,
                "context": context,
            },
        )
        return _representation(feedback)

    def add_note(
        self,
        user,
        data: object,
        *,
        conversation: AgentConversation | None = None,
        limit: int | None = None,
    ) -> RecruitingFeedback:
        """Keep a note about ``conversation``'s search, or about the tool.

        ``limit`` is how many of the search's people the owner sees, so the
        size kept in ``context`` is the one they saw. Raises ``FeedbackError``
        for a body it does not accept, an empty comment included.
        """
        errors: dict[str, list[str]] = {}
        if not isinstance(data, dict):
            raise FeedbackError({"detail": ["Expected an object."]})
        comment = _comment(data, errors)
        if not comment and "comment" not in errors:
            errors["comment"] = ["Write something first."]
        if errors:
            raise FeedbackError(errors)
        context = {}
        if conversation is not None:
            summary = self.lists.summary(conversation, limit=limit)
            context = {
                "title": conversation.title,
                "list_version": summary["version"],
                "people_shown": summary["count"],
                "filters": self.lists.filters(conversation).as_dict(),
            }
        return RecruitingFeedback.objects.create(
            user=user, conversation=conversation, comment=comment, context=context
        )
