"""Settings-backed knobs for "Ask about this proposal".

Every field is overridable through a ``PAGE_ASK_<FIELD>`` Django setting (for
example ``PAGE_ASK_BODY_MAX_CHARS``); the defaults here are the production
baseline. ``from_settings`` reads settings at call time, so per-test
``override_settings`` takes effect.
"""

from dataclasses import dataclass, fields

from django.conf import settings


@dataclass(frozen=True)
class PageAskConfig:
    # What the model reads, in characters of text.
    body_max_chars: int = 120_000
    min_body_chars: int = 500
    rfp_max_chars: int = 4_000
    max_rfps: int = 2
    ai_review_max_chars: int = 20_000
    review_max_chars: int = 12_000
    reviews_max_total_chars: int = 36_000
    max_reviews: int = 6
    update_max_chars: int = 4_000
    max_updates: int = 5
    key_insights_max_chars: int = 4_000

    # One answer.
    answer_max_tokens: int = 1_500
    questions_max_tokens: int = 800
    request_timeout_seconds: int = 30
    max_sources: int = 6
    max_followups: int = 3

    @classmethod
    def from_settings(cls) -> PageAskConfig:
        defaults = cls()
        return cls(
            **{
                field.name: getattr(
                    settings,
                    f"PAGE_ASK_{field.name.upper()}",
                    getattr(defaults, field.name),
                )
                for field in fields(cls)
            }
        )
