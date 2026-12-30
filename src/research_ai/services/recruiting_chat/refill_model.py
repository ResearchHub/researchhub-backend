"""The model calls of a refill job: one that picks people, some that write
reasons.

Each is a single model call that answers through one tool, on the chat's own
model at its lowest effort. Spend is checked against and recorded to the
user's daily AI budget under ``RECRUITING_REFILL_FEATURE``, as email lookups'
is, and no call starts once the job is over. What the model answers is read
leniently and proves nothing: ``refill_list`` decides what is done with it.
"""

from collections.abc import Callable
from dataclasses import dataclass

from research_ai.models import AgentConversation
from research_ai.prompts.recruiting_chat_prompts import (
    build_refill_pick_system_prompt,
    build_refill_pick_user_prompt,
    build_refill_reasons_system_prompt,
    build_refill_reasons_user_prompt,
)
from research_ai.services.agent import (
    AgentService,
    LLMProvider,
    Tool,
    Toolset,
    resolve_provider,
    split_model_ref,
)
from research_ai.services.agent.model_capabilities import model_capabilities
from research_ai.services.recruiting_chat.list_service import author_id
from research_ai.services.recruiting_chat.refill_list import Material, Pick
from research_ai.services.usage_budget import (
    AgentLoopBudgetRecorder,
    resolve_ai_tier,
    resolve_default_model,
)
from research_ai.services.usage_budget.config import RECRUITING_REFILL_FEATURE

SUBMIT_PICKS = "submit_picks"
SUBMIT_REASONS = "submit_reasons"
# Room for the model's thinking as well as its answer.
_MAX_TOKENS = 16_384

_PICKS_SCHEMA = {
    "type": "object",
    "properties": {
        "picks": {
            "type": "array",
            "description": "The people to add, best fit first; empty for nobody.",
            "items": {
                "type": "object",
                "properties": {
                    "openalex_id": {"type": "string"},
                    "below": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Number of the last person on the list "
                        "who fits better; 0 for none.",
                    },
                },
                "required": ["openalex_id", "below"],
            },
        }
    },
    "required": ["picks"],
}
_REASONS_SCHEMA = {
    "type": "object",
    "properties": {
        "reasons": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "openalex_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["openalex_id", "reason"],
            },
        }
    },
    "required": ["reasons"],
}


@dataclass(frozen=True)
class _Answer:
    """The tool a call answers through, and the key its people come under."""

    tool: str
    key: str
    description: str
    schema: dict


_PICK = _Answer(
    SUBMIT_PICKS,
    "picks",
    "Give the people to add to the list and their places.",
    _PICKS_SCHEMA,
)
_REASON = _Answer(
    SUBMIT_REASONS, "reasons", "Give the reason for each person.", _REASONS_SCHEMA
)


class RefillModelError(RuntimeError):
    """The model gave no answer that can be read."""


class JobOverError(InterruptedError):
    """The job was over before the call was made."""


def chat_model_ref(conversation: AgentConversation) -> str:
    """The model the chat's turns run on."""
    pinned = (
        conversation.executions.exclude(model="")
        .order_by("attempt")
        .values_list("model", flat=True)
        .first()
    )
    return pinned or resolve_default_model(resolve_ai_tier(conversation.user))


def _default_provider(model_ref: str) -> LLMProvider:
    provider_name, model_id = split_model_ref(model_ref)
    supported = model_capabilities(provider_name, model_id or "").effort
    effort = next((level for level in ("low", "none") if level in supported), None)
    # As the chat's own turns do, in case its model refuses the conversation.
    return resolve_provider(model_ref, effort=effort, refusal_fallback=True)


class _Guard:
    """An inner loop recorder that lets no call start once the job is over."""

    def __init__(self, at_work: Callable[[], bool]):
        self._at_work = at_work

    def before_model_call(self) -> None:
        if not self._at_work():
            raise JobOverError("the refill job is over")

    def record_message(self, message, *, turn=None) -> None:
        # This recorder only stops calls; it keeps no messages.
        pass


class RefillModel:
    """``provider_factory`` (model ref -> provider) is injectable. A provider is
    built per call, so calls may run on several threads at once."""

    def __init__(self, *, provider_factory: Callable[[str], LLMProvider] | None = None):
        self._provider_factory = provider_factory or _default_provider

    def pick(
        self, conversation: AgentConversation, material: Material, at_work
    ) -> list[Pick]:
        """The people to add, in the model's order."""
        answer = self._ask(
            conversation,
            _PICK,
            build_refill_pick_system_prompt(),
            build_refill_pick_user_prompt(material),
            at_work,
        )
        return [
            Pick(openalex_id, self._below(item, material))
            for openalex_id, item in answer
        ]

    def reasons(
        self,
        conversation: AgentConversation,
        material: Material,
        people: list[dict],
        at_work,
    ) -> dict[str, object]:
        """What the model wrote for each of ``people`` it answered for."""
        answer = self._ask(
            conversation,
            _REASON,
            build_refill_reasons_system_prompt(),
            build_refill_reasons_user_prompt(material, people),
            at_work,
        )
        asked = {person["openalex_id"] for person in people}
        return {
            openalex_id: item.get("reason")
            for openalex_id, item in answer
            if openalex_id in asked
        }

    @staticmethod
    def _below(item: dict, material: Material) -> int:
        """Where the model put a person; below everyone if it did not say."""
        below = item.get("below")
        if isinstance(below, bool) or not isinstance(below, int):
            return len(material.listed)
        return max(0, min(below, len(material.listed)))

    def _ask(
        self,
        conversation: AgentConversation,
        kind: _Answer,
        system_prompt: str,
        user_prompt: str,
        at_work: Callable[[], bool],
    ) -> list[tuple[str, dict]]:
        """One model call; the people in its answer, by id."""
        submitted = []

        def submit(args: dict) -> dict:
            people = args.get(kind.key)
            if not isinstance(people, list):
                return {"error": f"{kind.key} must be a list"}
            submitted.extend(people)
            return {"submitted": True}

        tool = Tool(
            name=kind.tool,
            description=kind.description,
            input_schema=kind.schema,
            handler=submit,
            is_terminal=True,
        )
        model_ref = chat_model_ref(conversation)
        provider = self._provider_factory(model_ref)
        provider_name, model_id = split_model_ref(model_ref)
        agent = AgentService(provider=provider, max_iterations=1).create_agent(
            Toolset([tool]),
            system_prompt=system_prompt,
            max_tokens=_MAX_TOKENS,
            recorder=AgentLoopBudgetRecorder(
                user=conversation.user,
                feature=RECRUITING_REFILL_FEATURE,
                provider=provider_name,
                model_id=getattr(provider, "model_id", None) or model_id or "",
                recorder=_Guard(at_work),
            ),
        )
        result = agent.run(user_prompt)
        if result.stop_reason != "stop_tool":
            raise RefillModelError(f"the model did not call {kind.tool}")
        return [
            (openalex_id, item)
            for item in submitted
            if isinstance(item, dict)
            and (openalex_id := author_id(item.get("openalex_id")))
        ]
