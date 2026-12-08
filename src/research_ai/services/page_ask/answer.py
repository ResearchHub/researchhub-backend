"""One non-streamed answer to a question about a proposal page, and the call
that writes candidate questions.

Chip answers and (later) typed answers share this prompt, parser and checks,
so one test set covers both.
"""

import time
from dataclasses import dataclass, field

from django.conf import settings
from openai import OpenAI

from research_ai.prompts.page_ask_prompts import (
    build_answer_user_prompt,
    build_questions_user_prompt,
    page_ask_questions_system_prompt,
    page_ask_system_prompt,
)
from research_ai.services.agent import (
    AssistantTurn,
    LLMProvider,
    Message,
    OpenRouterProvider,
    ProviderError,
    StopReason,
    TextBlock,
)
from research_ai.services.agent.providers.openrouter import OPENROUTER_BASE_URL
from research_ai.services.agent.types import TurnUsage
from research_ai.services.llm_models import PAGE_ASK_PRECOMPUTE, ModelRole
from research_ai.services.page_ask.config import PageAskConfig
from research_ai.services.page_ask.context import PageContext
from research_ai.services.page_ask.validation import (
    CandidateQuestion,
    check_sources,
    parse_answer,
    parse_questions,
    says_not_stated,
    valid_labels,
)


class PageAskModelError(Exception):
    """The model call failed or returned nothing usable."""


@dataclass
class PageAnswer:
    markdown: str
    sources: list[dict]
    followups: list[str]
    refusal_kind: str | None
    not_stated: bool
    quotes_dropped: int
    meta_found: bool
    usage: list[TurnUsage] = field(default_factory=list)
    latency_ms: int = 0

    @property
    def is_refusal(self) -> bool:
        return self.refusal_kind is not None


def _default_provider(role: ModelRole, config: PageAskConfig) -> LLMProvider:
    if not settings.OPENROUTER_API_KEY:
        raise PageAskModelError("OPENROUTER_API_KEY is not configured")
    client = OpenAI(
        base_url=OPENROUTER_BASE_URL,
        api_key=settings.OPENROUTER_API_KEY,
        timeout=config.request_timeout_seconds,
        max_retries=1,
    )
    return OpenRouterProvider(client=client, model_id=role.model_id)


class PageAskAnswerer:
    def __init__(
        self,
        provider: LLMProvider | None = None,
        role: ModelRole = PAGE_ASK_PRECOMPUTE,
        config: PageAskConfig | None = None,
    ):
        self._provider = provider
        self._role = role
        self._config = config or PageAskConfig.from_settings()

    @property
    def model_id(self) -> str:
        return self._role.model_id

    def answer(
        self,
        context: PageContext,
        question: str,
        notice: str | None = None,
        existing_followups: list[str] | None = None,
    ) -> PageAnswer:
        """Answer ``question`` from ``context`` only, with checked quotes.

        ``existing_followups`` are labels the follow-ups must not repeat (the
        chips already shown)."""
        started = time.monotonic()
        turn = self._complete(
            page_ask_system_prompt(),
            build_answer_user_prompt(context, question, notice),
            self._config.answer_max_tokens,
        )
        parsed = parse_answer(turn.text)
        markdown, sources, dropped = check_sources(
            parsed, context, self._config.max_sources
        )
        if not markdown:
            raise PageAskModelError("model returned no answer text")
        followups = valid_labels(
            parsed.followups,
            context,
            [question, *(existing_followups or [])],
            self._config.max_followups,
        )
        return PageAnswer(
            markdown=markdown,
            sources=sources,
            followups=followups,
            refusal_kind=parsed.refusal_kind,
            not_stated=says_not_stated(markdown),
            quotes_dropped=dropped,
            meta_found=parsed.meta_found,
            usage=[turn.usage] if turn.usage else [],
            latency_ms=int((time.monotonic() - started) * 1000),
        )

    def write_questions(
        self, context: PageContext
    ) -> tuple[list[CandidateQuestion], TurnUsage | None]:
        """Candidate questions for this page, unvalidated."""
        turn = self._complete(
            page_ask_questions_system_prompt(),
            build_questions_user_prompt(context),
            self._config.questions_max_tokens,
        )
        return parse_questions(turn.text), turn.usage

    def _complete(
        self, system_prompt: str, user_prompt: str, max_tokens: int
    ) -> AssistantTurn:
        if self._provider is None:
            self._provider = _default_provider(self._role, self._config)
        try:
            turn = self._provider.complete(
                system_prompt=system_prompt,
                messages=[Message(role="user", content=[TextBlock(text=user_prompt)])],
                rendered_tools=[],
                max_tokens=max_tokens,
                temperature=0.2,
            )
        except ProviderError as e:
            raise PageAskModelError(str(e)) from e
        if turn.stop_reason == StopReason.CONTENT_FILTERED:
            raise PageAskModelError("the provider refused the request")
        return turn
