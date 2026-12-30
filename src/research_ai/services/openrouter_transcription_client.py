"""Speech-to-text through OpenRouter (``POST /audio/transcriptions``).

https://openrouter.ai/docs/guides/overview/multimodal/stt
"""

import base64
from dataclasses import dataclass

import httpx


class OpenRouterTranscriptionError(RuntimeError):
    """OpenRouter refused the request or returned no transcript."""


@dataclass(frozen=True)
class Transcript:
    """What was said, and what OpenRouter reported it cost."""

    text: str
    cost_microusd: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None


class OpenRouterTranscriptionClient:
    URL = "https://openrouter.ai/api/v1/audio/transcriptions"
    TIMEOUT_SECONDS = 60

    def __init__(self, api_key: str, http: httpx.Client | None = None):
        self.api_key = api_key
        self.http = (
            http if http is not None else httpx.Client(timeout=self.TIMEOUT_SECONDS)
        )

    def transcribe(self, *, model: str, audio: bytes, audio_format: str) -> Transcript:
        """The words spoken in ``audio``; empty when there are none."""
        response = self.http.post(
            self.URL,
            headers={"Authorization": f"Bearer {self.api_key}"},
            json={
                "model": model,
                "input_audio": {
                    "data": base64.b64encode(audio).decode(),
                    "format": audio_format,
                },
                # Only endpoints that keep neither the audio nor the transcript.
                "provider": {"zdr": True},
            },
        )
        # A redirect is a failure too; ``is_error`` only covers 4xx and 5xx.
        if not response.is_success:
            raise OpenRouterTranscriptionError(
                f"OpenRouter transcription request failed ({response.status_code}): "
                f"{response.text[:500]}"
            )
        payload = response.json()
        text = payload.get("text")
        if not isinstance(text, str):
            raise OpenRouterTranscriptionError("OpenRouter returned no transcript")
        usage = payload.get("usage") or {}
        cost = usage.get("cost")
        return Transcript(
            text=text.strip(),
            # Reported in USD; the budget counts micro-USD.
            cost_microusd=round(cost * 1_000_000) if cost is not None else None,
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
        )
