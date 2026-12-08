"""The page text the model reads for one proposal, and its content hash.

Sources, in the order the model sees them:

- ``P1``…: the proposal body, cut at headings.
- ``F1``: stable funding facts (goal, deadline, status). Amount raised,
  contributors and time left stay out: they change on every contribution.
- ``R1``…: linked RFPs (their structured terms, not the RFP body).
- ``A1``: the AI review.
- ``V1``…: human reviews the Foundation has assessed. Unassessed reviews and
  other comments are neither read nor counted, so posting them cannot steer an
  answer or force a new generation.
- ``K1``: Key insights, when they exist. Context for the model, never a
  quoted source.
- ``U1``…: the authors' own updates, newest first.

The hash covers everything the model reads, so the same page never pays twice.
"""

import hashlib
import json
from dataclasses import asdict, dataclass, field
from decimal import Decimal

from django.contrib.contenttypes.models import ContentType

from ai_peer_review.models import ProposalKeyInsight, Status
from purchase.related_models.fundraise_model import Fundraise
from purchase.related_models.grant_application_model import GrantApplication
from research_ai.services.page_ask.comment_text import comment_text
from research_ai.services.page_ask.config import PageAskConfig
from research_ai.services.page_ask.html_sections import html_to_sections, tidy_text
from researchhub_comment.constants.rh_comment_thread_types import (
    AUTHOR_UPDATE,
    COMMUNITY_REVIEW,
)
from researchhub_comment.models import RhCommentModel
from researchhub_document.related_models.researchhub_post_model import (
    ResearchhubPost,
)
from user.models import User

TRUNCATED = "\n[TRUNCATED]"
_MAX_AUTHORS = 20

PROPOSAL = "proposal"
FUNDING = "funding"
RFP = "rfp"
AI_REVIEW = "ai_review"
REVIEW = "review"
UPDATE = "update"
KEY_INSIGHTS = "key_insights"


@dataclass(frozen=True)
class PageSource:
    key: str
    type: str
    label: str
    text: str
    target: dict | None = None
    author_name: str | None = None
    # Key insights inform answers but are not quoted: they summarise sources
    # the reader can open instead.
    quotable: bool = True


@dataclass(frozen=True)
class PageContext:
    post_id: int
    title: str
    authors: list[str]
    sources: list[PageSource] = field(default_factory=list)

    @property
    def body_chars(self) -> int:
        return sum(len(s.text) for s in self.sources if s.type == PROPOSAL)

    @property
    def content_hash(self) -> str:
        canonical = json.dumps(
            {
                "title": self.title,
                "authors": self.authors,
                "sources": [asdict(source) for source in self.sources],
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode()).hexdigest()

    def source(self, key: str) -> PageSource | None:
        return next((s for s in self.sources if s.key == key), None)

    @property
    def quotable_sources(self) -> list[PageSource]:
        return [s for s in self.sources if s.quotable]

    @property
    def reviews_read(self) -> int:
        return sum(1 for s in self.sources if s.type in (REVIEW, AI_REVIEW))


class PageContextBuilder:
    def __init__(self, config: PageAskConfig | None = None):
        self._config = config or PageAskConfig.from_settings()

    def build(self, post: ResearchhubPost, body_html: str | None = None) -> PageContext:
        """``body_html`` overrides the stored body file (tests; the file is not
        written under ``TESTING``)."""
        sources: list[PageSource] = []
        sources += self._proposal_sources(post, body_html)
        funding = self._funding_source(post)
        if funding is not None:
            sources.append(funding)
        sources += self._rfp_sources(post)
        sources += self._review_sources(post)
        key_insights = self._key_insights_source(post)
        if key_insights is not None:
            sources.append(key_insights)
        sources += self._update_sources(post)
        return PageContext(
            post_id=post.id,
            title=tidy_text(post.title or ""),
            authors=[
                tidy_text(author.full_name)
                for author in post.ordered_authors
                if author.full_name.strip()
            ][:_MAX_AUTHORS],
            sources=sources,
        )

    def _proposal_sources(
        self, post: ResearchhubPost, body_html: str | None
    ) -> list[PageSource]:
        html = body_html if body_html is not None else post.get_full_markdown()
        if html:
            sections = html_to_sections(html)
        else:
            text = tidy_text(post.renderable_text or "")
            sections = [_PlainSection(text)] if text else []

        sources = []
        budget = self._config.body_max_chars
        for index, section in enumerate(sections, start=1):
            if budget <= 0:
                break
            text = _cut(section.text, budget)
            budget -= len(section.text)
            sources.append(
                PageSource(
                    key=f"P{index}",
                    type=PROPOSAL,
                    label=f"Proposal · {section.heading}"
                    if section.heading
                    else "Proposal",
                    text=text,
                    target={
                        "tab": "proposal",
                        "heading": section.heading,
                        "heading_id": section.heading_id,
                    },
                )
            )
        return sources

    def _funding_source(self, post: ResearchhubPost) -> PageSource | None:
        fundraise = post.unified_document.fundraises.order_by("created_date").first()
        if fundraise is None:
            return None
        lines = []
        if fundraise.goal_amount:
            goal = _amount(fundraise.goal_amount, fundraise.goal_currency)
            lines.append(f"Funding goal: {goal}")
        if fundraise.end_date:
            lines.append(f"Deadline: {fundraise.end_date:%B %-d, %Y}")
        lines.append(f"Funding status: {_fundraise_status(fundraise)}")
        return PageSource(
            key="F1", type=FUNDING, label="Funding", text="\n".join(lines), target=None
        )

    def _rfp_sources(self, post: ResearchhubPost) -> list[PageSource]:
        applications = (
            GrantApplication.objects.filter(preregistration_post=post)
            .select_related("grant__unified_document")
            .order_by("created_date", "id")
        )
        sources = []
        for application in applications:
            if len(sources) >= self._config.max_rfps:
                break
            grant = application.grant
            if grant.unified_document is None or grant.unified_document.is_removed:
                continue
            rfp_post = grant.unified_document.posts.first()
            name = grant.short_title or grant.organization or "RFP"
            lines = [f"RFP: {name}"]
            if grant.organization:
                lines.append(f"Funder: {grant.organization}")
            if grant.amount:
                lines.append(f"Funding: {_amount(grant.amount, grant.currency)}")
            if grant.end_date:
                lines.append(f"Application deadline: {grant.end_date:%B %-d, %Y}")
            if grant.description:
                lines.append(tidy_text(grant.description))
            sources.append(
                PageSource(
                    key=f"R{len(sources) + 1}",
                    type=RFP,
                    label=f"RFP · {name}",
                    text=_cut("\n".join(lines), self._config.rfp_max_chars),
                    target={"rfp_post_id": rfp_post.id} if rfp_post else None,
                )
            )
        return sources

    def _review_sources(self, post: ResearchhubPost) -> list[PageSource]:
        config = self._config
        ai_user = User.objects.get_ai_expert_account()
        reviews = _root_comments(post).filter(comment_type=COMMUNITY_REVIEW)
        sources = []

        if ai_user is not None:
            ai_review = (
                reviews.filter(created_by=ai_user).order_by("-created_date").first()
            )
            text = comment_text(ai_review) if ai_review else ""
            if text:
                sources.append(
                    PageSource(
                        key="A1",
                        type=AI_REVIEW,
                        label="AI review",
                        text=_cut(text, config.ai_review_max_chars),
                        target={"tab": "reviews", "comment_id": ai_review.id},
                    )
                )

        assessed = (
            reviews.filter(reviews__is_assessed=True)
            .select_related("created_by")
            .distinct()
            .order_by("created_date", "id")
        )
        if ai_user is not None:
            assessed = assessed.exclude(created_by=ai_user)
        budget = config.reviews_max_total_chars
        for comment in assessed:
            if (
                budget <= 0
                or len([s for s in sources if s.type == REVIEW]) >= config.max_reviews
            ):
                break
            text = comment_text(comment)
            if not text:
                continue
            text = _cut(text, min(config.review_max_chars, budget))
            budget -= len(text)
            name = _user_name(comment.created_by)
            index = len([s for s in sources if s.type == REVIEW]) + 1
            sources.append(
                PageSource(
                    key=f"V{index}",
                    type=REVIEW,
                    label=f"Review · {name}" if name else "Review",
                    text=text,
                    target={"tab": "reviews", "comment_id": comment.id},
                    author_name=name or None,
                )
            )
        return sources

    def _key_insights_source(self, post: ResearchhubPost) -> PageSource | None:
        insight = (
            ProposalKeyInsight.objects.filter(
                proposal_review__unified_document=post.unified_document,
                status=Status.COMPLETED,
            )
            .order_by("-updated_date")
            .first()
        )
        if insight is None:
            return None
        lines = [tidy_text(insight.tldr)] if insight.tldr else []
        for item in insight.items.order_by("item_type", "id"):
            line = f"{item.item_type.capitalize()}: {item.label}"
            if item.description:
                line += f" ({item.description})"
            lines.append(tidy_text(line))
        text = "\n".join(line for line in lines if line)
        if not text:
            return None
        return PageSource(
            key="K1",
            type=KEY_INSIGHTS,
            label="Key insights",
            text=_cut(text, self._config.key_insights_max_chars),
            target=None,
            quotable=False,
        )

    def _update_sources(self, post: ResearchhubPost) -> list[PageSource]:
        updates = (
            _root_comments(post)
            .filter(thread__thread_type=AUTHOR_UPDATE)
            .order_by("-created_date", "-id")[: self._config.max_updates]
        )
        sources = []
        for comment in updates:
            text = comment_text(comment)
            if not text:
                continue
            sources.append(
                PageSource(
                    key=f"U{len(sources) + 1}",
                    type=UPDATE,
                    label=f"Author update · {comment.created_date:%B %-d, %Y}",
                    text=_cut(text, self._config.update_max_chars),
                    target={"tab": "updates", "comment_id": comment.id},
                    author_name=_user_name(comment.created_by) or None,
                )
            )
        return sources


@dataclass(frozen=True)
class _PlainSection:
    text: str
    heading: str | None = None
    heading_id: str | None = None


def _root_comments(post: ResearchhubPost):
    return RhCommentModel.objects.filter(
        thread__content_type=ContentType.objects.get_for_model(ResearchhubPost),
        thread__object_id=post.id,
        parent__isnull=True,
        is_removed=False,
    )


def _cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(limit - len(TRUNCATED), 0)].rstrip() + TRUNCATED


def _user_name(user) -> str:
    if user is None:
        return ""
    return " ".join(f"{user.first_name or ''} {user.last_name or ''}".split())


def _amount(value: Decimal, currency: str | None) -> str:
    currency = (currency or "USD").upper()
    number = f"{value:,.0f}" if value == value.to_integral_value() else f"{value:,.2f}"
    return f"${number}" if currency == "USD" else f"{number} {currency}"


def _fundraise_status(fundraise: Fundraise) -> str:
    if fundraise.status == Fundraise.OPEN:
        return "expired" if fundraise.is_expired() else "open"
    if fundraise.status == Fundraise.COMPLETED:
        return "completed"
    return "closed"
