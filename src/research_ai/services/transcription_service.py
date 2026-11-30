"""Speech to text for the chat composers (the assistant and Recruiting).

The API never calls the model: it checks the recording, holds it in the cache
and queues a worker task; the client polls for the transcript. Nothing is
written to the database or to storage. The worker deletes the recording before
transcribing it, and recording and transcript otherwise expire by themselves.
"""

import io
import logging
import uuid
import wave
from collections.abc import Callable
from dataclasses import dataclass

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache as default_cache

from research_ai.services.agent.types import TurnUsage
from research_ai.services.openrouter_transcription_client import (
    OpenRouterTranscriptionClient,
    Transcript,
)
from research_ai.services.usage_budget import (
    UsageLimitExceededError,
    check_spend_admission,
    record,
)
from research_ai.services.usage_budget.config import TRANSCRIPTION_FEATURE

logger = logging.getLogger(__name__)

PENDING = "pending"
READY = "ready"
FAILED = "failed"

MAX_SECONDS = 3 * 60
# Clients stop themselves at the limit, and stopping is not exact.
_GRACE_SECONDS = 5
# 16 kHz mono 16-bit PCM, what the composers send.
SAMPLE_RATE = 16_000
_SAMPLE_WIDTH = 2
MAX_BYTES = (MAX_SECONDS + _GRACE_SECONDS) * SAMPLE_RATE * _SAMPLE_WIDTH + 1024

# A recording still queued after this is dropped unpaid: its sender gave up.
RECORDING_TTL_SECONDS = 2 * 60
RESULT_TTL_SECONDS = 5 * 60
# Above the client's own timeout.
TIME_LIMIT_SECONDS = OpenRouterTranscriptionClient.TIMEOUT_SECONDS + 30


class InvalidRecordingError(ValueError):
    """The upload is not a recording that can be transcribed; has a user message."""

    code = "recording_invalid"


class TranscriptionEnqueueError(RuntimeError):
    """The recording could not be held or queued."""


@dataclass(frozen=True)
class Transcription:
    """Where a recording stands: ``pending``, ``ready`` (with text) or ``failed``."""

    id: str
    status: str
    text: str | None = None


def _enqueue_transcription(user_id: int, transcription_id: str) -> None:
    # Imported here: the tasks module imports this one.
    from research_ai.tasks import transcribe_recording_task

    transcribe_recording_task.delay(user_id, transcription_id)


class TranscriptionService:
    MODEL = "mistralai/voxtral-mini-transcribe-3-0"
    AUDIO_FORMAT = "wav"

    def __init__(
        self,
        client: OpenRouterTranscriptionClient | None = None,
        cache=default_cache,
        enqueue: Callable[[int, str], None] | None = None,
    ):
        self._client = client
        self._cache = cache
        self._enqueue = enqueue if enqueue is not None else _enqueue_transcription

    def start(self, user, audio: bytes) -> Transcription:
        """Hold ``audio`` and queue its transcription.

        Raises ``InvalidRecordingError`` for anything but a short 16 kHz mono
        WAV, and ``UsageLimitExceededError`` once the user's daily AI budget is
        spent; transcribing spends it, in dollars only.
        """
        check_recording(audio)
        check_spend_admission(user)
        transcription_id = str(uuid.uuid4())
        audio_key = _audio_key(user.id, transcription_id)
        try:
            self._cache.set(audio_key, audio, RECORDING_TTL_SECONDS)
            pending = self._store(user.id, transcription_id, PENDING)
            self._enqueue(user.id, transcription_id)
        except Exception as error:  # noqa: BLE001 - cache and broker clients vary
            logger.exception("could not queue a transcription")
            raise TranscriptionEnqueueError(str(error)) from error
        return pending

    def get_for_user(self, user, transcription_id: str) -> Transcription | None:
        """The user's transcription; ``None`` for another's, or once expired."""
        state = self._cache.get(_result_key(user.id, transcription_id))
        return Transcription(transcription_id, **state) if state else None

    def run(self, user_id: int, transcription_id: str) -> None:
        """Transcribe a held recording and store the result (worker side)."""
        audio_key = _audio_key(user_id, transcription_id)
        audio = self._cache.get(audio_key)
        # Deleting claims the recording: a redelivered task must not pay twice.
        # One that expired in the queue is dropped; its client stopped waiting.
        if audio is None or not self._cache.delete(audio_key):
            return
        try:
            transcript = self._transcribe(user_id, audio)
        except UsageLimitExceededError:
            transcript = None
        except Exception:  # noqa: BLE001 - provider errors vary
            logger.exception("transcription failed")
            transcript = None
        if transcript is None:
            self._store(user_id, transcription_id, FAILED)
            return
        self._store(user_id, transcription_id, READY, transcript.text)

    def _transcribe(self, user_id: int, audio: bytes) -> Transcript | None:
        user = get_user_model().objects.filter(id=user_id).first()
        if user is None:
            return None
        # The key is set on the workers, not the API servers that queue this.
        if self._client is None:
            if not settings.OPENROUTER_API_KEY:
                logger.error("OPENROUTER_API_KEY is not configured")
                return None
            self._client = OpenRouterTranscriptionClient(settings.OPENROUTER_API_KEY)
        # The budget may have been spent since the recording was queued.
        check_spend_admission(user)
        transcript = self._client.transcribe(
            model=self.MODEL, audio=audio, audio_format=self.AUDIO_FORMAT
        )
        self._record_usage(user, transcript)
        return transcript

    def _record_usage(self, user, transcript: Transcript) -> None:
        """Charge the user's daily budget what OpenRouter billed."""
        if transcript.cost_microusd is None:
            logger.warning("OpenRouter reported no cost for a transcription")
        try:
            record(
                user,
                TRANSCRIPTION_FEATURE,
                "openrouter",
                self.MODEL,
                TurnUsage(
                    input_tokens=transcript.input_tokens,
                    output_tokens=transcript.output_tokens,
                    provider_cost_microusd=transcript.cost_microusd,
                ),
            )
        except Exception:  # noqa: BLE001 - accounting must not lose the words
            logger.exception("could not record transcription usage")

    def _store(
        self, user_id: int, transcription_id: str, status: str, text: str | None = None
    ) -> Transcription:
        self._cache.set(
            _result_key(user_id, transcription_id),
            {"status": status, "text": text},
            RESULT_TTL_SECONDS,
        )
        return Transcription(transcription_id, status, text)


def check_recording(audio: bytes) -> None:
    """Refuse anything but a 16 kHz mono 16-bit WAV of at most ``MAX_SECONDS``.

    The length is measured from the bytes sent, not the header's claim, so it
    bounds what the recording can cost.
    """
    if len(audio) > MAX_BYTES:
        raise InvalidRecordingError("This recording is too long.")
    try:
        with wave.open(io.BytesIO(audio), "rb") as recording:
            shape = (
                recording.getnchannels(),
                recording.getsampwidth(),
                recording.getframerate(),
            )
            frames = recording.readframes(recording.getnframes())
    # A chunk that claims to outrun the file is a RuntimeError.
    except (wave.Error, EOFError, RuntimeError) as error:
        raise InvalidRecordingError("This recording could not be read.") from error
    if shape != (1, _SAMPLE_WIDTH, SAMPLE_RATE):
        raise InvalidRecordingError("This recording could not be read.")
    if not frames:
        raise InvalidRecordingError("This recording is empty.")


def _audio_key(user_id: int, transcription_id: str) -> str:
    return f"research_ai:transcription:{user_id}:{transcription_id}:audio"


def _result_key(user_id: int, transcription_id: str) -> str:
    return f"research_ai:transcription:{user_id}:{transcription_id}:result"
