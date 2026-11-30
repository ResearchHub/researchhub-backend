import base64
import io
import json
import wave
from types import SimpleNamespace
from unittest import TestCase as UnitTestCase
from unittest.mock import patch

import httpx
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.test import APITestCase

from research_ai.models import LLMUsageEvent
from research_ai.services import transcription_service
from research_ai.services.openrouter_transcription_client import (
    OpenRouterTranscriptionClient,
    OpenRouterTranscriptionError,
    Transcript,
)
from research_ai.services.transcription_service import (
    FAILED,
    MAX_SECONDS,
    PENDING,
    READY,
    InvalidRecordingError,
    TranscriptionEnqueueError,
    TranscriptionService,
    check_recording,
)
from research_ai.services.usage_budget import UsageLimitExceededError, budget_status
from research_ai.services.usage_budget.config import DEFAULT_DAILY_BUDGET_MICROUSD
from research_ai.tasks import transcribe_recording_task


def _wav(seconds=1.0, rate=16_000, channels=1, width=2) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as recording:
        recording.setnchannels(channels)
        recording.setsampwidth(width)
        recording.setframerate(rate)
        recording.writeframes(b"\1" * (int(seconds * rate) * channels * width))
    return output.getvalue()


def _user(name="speaker"):
    email = f"{name}@researchhub_test.com"
    return get_user_model().objects.create_user(
        username=email, password="password", email=email
    )


class FakeClient:
    def __init__(self, transcript=None, error=None, on_call=None):
        self.transcript = transcript or Transcript("CRISPR screens", 120)
        self.error = error
        self.on_call = on_call
        self.calls = []

    def transcribe(self, **kwargs):
        self.calls.append(kwargs)
        if self.on_call is not None:
            self.on_call()
        if self.error is not None:
            raise self.error
        return self.transcript


class CheckRecordingTests(UnitTestCase):
    def test_accepts_a_recording_at_the_limit(self):
        # Act & Assert
        check_recording(_wav(MAX_SECONDS))

    def test_refuses_what_cannot_be_transcribed(self):
        # Arrange
        refused = {
            "not audio": b"hello",
            "no bytes": b"",
            "no frames": _wav(0),
            "too long": _wav(MAX_SECONDS + 10),
            "stereo": _wav(channels=2),
            "other rate": _wav(rate=44_100),
            "other width": _wav(width=1),
        }

        for name, audio in refused.items():
            # Act & Assert
            with self.subTest(name), self.assertRaises(InvalidRecordingError):
                check_recording(audio)

    def test_a_header_claiming_little_does_not_hide_a_long_recording(self):
        # Arrange
        audio = bytearray(_wav(MAX_SECONDS + 10))
        audio[40:44] = (3200).to_bytes(4, "little")

        # Act & Assert
        with self.assertRaises(InvalidRecordingError):
            check_recording(bytes(audio))


class OpenRouterTranscriptionClientTests(UnitTestCase):
    def _client(self, handler):
        return OpenRouterTranscriptionClient(
            "or-test-key", http=httpx.Client(transport=httpx.MockTransport(handler))
        )

    def test_sends_the_audio_with_zero_retention_and_returns_the_words(self):
        # Arrange
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(
                200,
                json={"text": " hello \n", "usage": {"seconds": 9.2, "cost": 0.000508}},
            )

        # Act
        transcript = self._client(handler).transcribe(
            model="some/model", audio=b"bytes", audio_format="wav"
        )

        # Assert
        self.assertEqual(transcript, Transcript("hello", 508))
        self.assertEqual(str(requests[0].url), OpenRouterTranscriptionClient.URL)
        self.assertEqual(requests[0].headers["Authorization"], "Bearer or-test-key")
        self.assertEqual(
            json.loads(requests[0].content),
            {
                "model": "some/model",
                "input_audio": {
                    "data": base64.b64encode(b"bytes").decode(),
                    "format": "wav",
                },
                "provider": {"zdr": True},
            },
        )

    def test_a_refusal_or_a_missing_transcript_is_an_error(self):
        # Arrange
        responses = [
            httpx.Response(302, headers={"Location": "https://example.com"}),
            httpx.Response(400, text="bad format"),
            httpx.Response(200, json={"usage": {}}),
        ]

        for response in responses:
            client = self._client(lambda _, response=response: response)
            # Act & Assert
            with (
                self.subTest(response.status_code),
                self.assertRaises(OpenRouterTranscriptionError),
            ):
                client.transcribe(
                    model="some/model", audio=b"bytes", audio_format="wav"
                )


class TranscriptionServiceTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = _user()
        self.client = FakeClient()
        self.queued = []
        self.service = TranscriptionService(
            client=self.client, enqueue=lambda *args: self.queued.append(args)
        )

    def _start(self):
        return self.service.start(self.user, _wav())

    def _state(self, transcription):
        return self.service.get_for_user(self.user, transcription.id)

    def _spend_budget(self):
        LLMUsageEvent.objects.create(
            user=self.user,
            feature="notebook_chat",
            provider="openrouter",
            model="m",
            cost_microusd=DEFAULT_DAILY_BUDGET_MICROUSD,
        )

    def test_start_queues_without_calling_the_model(self):
        # Act
        started = self._start()

        # Assert
        self.assertEqual(self.queued, [(self.user.id, started.id)])
        self.assertEqual(self._state(started).status, PENDING)
        self.assertEqual(self.client.calls, [])

    def test_run_stores_the_words_and_charges_dollars_but_no_turn(self):
        # Arrange
        started = self._start()

        # Act
        self.service.run(*self.queued[0])

        # Assert
        state = self._state(started)
        self.assertEqual((state.status, state.text), (READY, "CRISPR screens"))
        self.assertEqual(self.client.calls[0]["audio"], _wav())
        usage = LLMUsageEvent.objects.get(user=self.user)
        self.assertEqual(usage.feature, "transcription")
        self.assertEqual(usage.cost_microusd, 120)
        self.assertEqual(budget_status(self.user).turns_used, 0)

    def test_the_recording_is_gone_before_the_model_hears_it(self):
        # Arrange
        started = self._start()
        audio_key = transcription_service._audio_key(self.user.id, started.id)
        held = []
        self.client.on_call = lambda: held.append(cache.get(audio_key))

        # Act
        self.service.run(*self.queued[0])

        # Assert
        self.assertEqual(held, [None])

    def test_a_redelivered_task_does_not_pay_twice(self):
        # Arrange
        started = self._start()
        self.service.run(*self.queued[0])

        # Act
        self.service.run(*self.queued[0])

        # Assert
        self.assertEqual(len(self.client.calls), 1)
        self.assertEqual(self._state(started).status, READY)

    def test_silence_is_ready_with_no_words(self):
        # Arrange
        self.client.transcript = Transcript("", 120)
        started = self._start()

        # Act
        self.service.run(*self.queued[0])

        # Assert
        state = self._state(started)
        self.assertEqual((state.status, state.text), (READY, ""))

    def test_a_provider_error_fails_the_transcription_uncharged(self):
        # Arrange
        self.client.error = OpenRouterTranscriptionError("no")
        started = self._start()

        # Act
        self.service.run(*self.queued[0])

        # Assert
        self.assertEqual(self._state(started).status, FAILED)
        self.assertFalse(LLMUsageEvent.objects.exists())

    @override_settings(OPENROUTER_API_KEY="")
    def test_a_worker_without_the_key_fails_the_transcription(self):
        # Arrange
        started = self._start()

        # Act
        TranscriptionService().run(*self.queued[0])

        # Assert
        self.assertEqual(self._state(started).status, FAILED)

    @override_settings(OPENROUTER_API_KEY="key")
    def test_a_worker_calls_the_model_with_its_own_key(self):
        # Arrange
        self._start()

        # Act
        with patch.object(
            transcription_service,
            "OpenRouterTranscriptionClient",
            return_value=self.client,
        ) as build:
            TranscriptionService().run(*self.queued[0])

        # Assert
        build.assert_called_once_with("key")
        self.assertEqual(len(self.client.calls), 1)

    def test_a_deleted_user_stops_the_paid_call(self):
        # Arrange
        started = self._start()
        user_id, _ = self.queued[0]
        get_user_model().objects.filter(id=user_id).delete()

        # Act
        self.service.run(*self.queued[0])

        # Assert
        self.assertEqual(self.client.calls, [])
        self.assertEqual(self._state(started).status, FAILED)

    def test_a_missing_cost_is_logged_and_keeps_the_words(self):
        # Arrange
        self.client.transcript = Transcript("CRISPR screens")
        started = self._start()

        # Act
        with self.assertLogs(transcription_service.logger, "WARNING"):
            self.service.run(*self.queued[0])

        # Assert
        self.assertEqual(self._state(started).status, READY)
        self.assertTrue(LLMUsageEvent.objects.filter(user=self.user).exists())

    def test_a_failed_accounting_write_keeps_the_words(self):
        # Arrange
        started = self._start()

        # Act
        with patch.object(
            transcription_service, "record", side_effect=RuntimeError("db")
        ):
            self.service.run(*self.queued[0])

        # Assert
        self.assertEqual(self._state(started).status, READY)

    def test_a_spent_budget_refuses_a_new_recording(self):
        # Arrange
        self._spend_budget()

        # Act & Assert
        with self.assertRaises(UsageLimitExceededError):
            self._start()
        self.assertEqual(self.queued, [])

    def test_a_budget_spent_while_queued_stops_the_paid_call(self):
        # Arrange
        started = self._start()
        self._spend_budget()

        # Act
        self.service.run(*self.queued[0])

        # Assert
        self.assertEqual(self.client.calls, [])
        self.assertEqual(self._state(started).status, FAILED)

    def test_the_worker_task_is_queued_by_default(self):
        # Act
        with patch.object(transcribe_recording_task, "delay") as delay:
            started = TranscriptionService().start(self.user, _wav())

        # Assert
        delay.assert_called_once_with(self.user.id, started.id)

    def test_a_broker_failure_is_reported(self):
        # Arrange
        def refuse(*_):
            raise ConnectionError("broker")

        service = TranscriptionService(client=self.client, enqueue=refuse)

        # Act & Assert
        with self.assertRaises(TranscriptionEnqueueError):
            service.start(self.user, _wav())

    def test_another_user_cannot_read_the_words(self):
        # Arrange
        started = self._start()

        # Act
        state = self.service.get_for_user(_user("other"), started.id)

        # Assert
        self.assertIsNone(state)

    def test_the_task_runs_the_service(self):
        # Act
        with patch.object(TranscriptionService, "run") as run:
            transcribe_recording_task(7, "abc")

        # Assert
        run.assert_called_once_with(7, "abc")


class TranscriptionViewTests(APITestCase):
    URL = "/api/research_ai/transcriptions/"
    ENQUEUE = "research_ai.services.transcription_service._enqueue_transcription"

    def setUp(self):
        cache.clear()
        self.user = _user()
        self.client.force_authenticate(self.user)

    def _post(self, audio=None):
        audio = _wav() if audio is None else audio
        upload = SimpleUploadedFile("recording.wav", audio, "audio/wav")
        with patch(self.ENQUEUE) as self.enqueue:
            return self.client.post(self.URL, {"audio": upload}, format="multipart")

    def test_requires_authentication(self):
        # Arrange
        self.client.force_authenticate(None)

        # Act
        response = self._post()

        # Assert
        self.assertEqual(response.status_code, 401)

    def test_a_blocked_user_is_refused(self):
        # Arrange
        self.user.probable_spammer = True
        self.user.save(update_fields=["probable_spammer"])

        # Act
        response = self._post()

        # Assert
        self.assertEqual(response.status_code, 403)

    def test_post_queues_and_the_id_polls_to_the_words(self):
        # Act
        response = self._post()

        # Assert
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.data["status"], PENDING)
        url = f"{self.URL}{response.data['id']}/"
        self.assertEqual(self.client.get(url).data["status"], PENDING)

        # Act
        TranscriptionService(client=FakeClient()).run(*self.enqueue.call_args.args)

        # Assert
        ready = self.client.get(url).data
        self.assertEqual((ready["status"], ready["text"]), (READY, "CRISPR screens"))

    def test_an_unreadable_or_missing_recording_is_a_400(self):
        # Act
        unreadable = self._post(b"not audio")
        empty = self._post(b"")
        missing = self.client.post(self.URL, {}, format="multipart")

        # Assert
        self.assertEqual(unreadable.status_code, 400)
        self.assertEqual(unreadable.data["code"], "recording_invalid")
        self.assertEqual(empty.status_code, 400)
        self.assertEqual(missing.status_code, 400)

    def test_a_chunk_larger_than_its_file_is_a_400(self):
        # Arrange
        malformed = b"RIFF\x0d\0\0\0WAVEJUNK\x64\0\0\0x"

        # Act
        response = self._post(malformed)

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["code"], "recording_invalid")
        self.enqueue.assert_not_called()

    def test_an_oversized_upload_is_not_read_whole(self):
        # Arrange
        oversized = b"\0" * (transcription_service.MAX_BYTES * 2)

        # Act
        with patch.object(
            TranscriptionService,
            "start",
            autospec=True,
            side_effect=TranscriptionService.start,
        ) as start:
            response = self._post(oversized)

        # Assert
        _, _, read = start.call_args.args
        self.assertEqual(len(read), transcription_service.MAX_BYTES + 1)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["code"], "recording_invalid")
        self.enqueue.assert_not_called()

    def test_a_spent_budget_is_a_429_with_its_code(self):
        # Arrange
        status = SimpleNamespace(as_dict=lambda: {"remaining": "0"})
        error = UsageLimitExceededError(status)

        # Act
        with patch.object(
            transcription_service, "check_spend_admission", side_effect=error
        ):
            response = self._post()

        # Assert
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.data["code"], "usage_limit_exceeded")

    def test_a_broker_failure_is_a_503_with_its_code(self):
        # Act
        with patch(self.ENQUEUE, side_effect=ConnectionError("broker")):
            response = self.client.post(
                self.URL,
                {"audio": SimpleUploadedFile("recording.wav", _wav(), "audio/wav")},
                format="multipart",
            )

        # Assert
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data["code"], "transcription_enqueue_failed")

    def test_another_users_transcription_is_a_404(self):
        # Arrange
        url = f"{self.URL}{self._post().data['id']}/"
        self.client.force_authenticate(_user("other"))

        # Act
        response = self.client.get(url)

        # Assert
        self.assertEqual(response.status_code, 404)
