import base64
import io
from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from PIL import Image

from note.models import GrantSettings, PreregistrationSettings
from note.tests.helpers import create_note
from research_ai.models import CoverImageGeneration, LLMUsageEvent, NoteCoverLogo
from research_ai.services.agent_persistence import AgentConversationService
from research_ai.services.cover_image_service import (
    CoverImageGenerationBusyError,
    CoverImageGenerationEnqueueError,
    CoverImageNoteError,
    CoverImageService,
)
from research_ai.services.openrouter_image_client import GeneratedImage
from research_ai.services.usage_budget import UsageLimitExceededError, budget_status
from research_ai.services.usage_budget.config import COVER_IMAGE_FEATURE
from research_ai.tests.agent_files.helpers import make_file
from researchhub_access_group.constants import ADMIN
from researchhub_access_group.models import Permission
from researchhub_document.models import ResearchhubUnifiedDocument


def _png(width: int = 42, height: int = 18) -> bytes:
    output = io.BytesIO()
    Image.new("RGBA", (width, height), (10, 20, 30, 255)).save(output, format="PNG")
    return output.getvalue()


def _generated(*, cost_microusd=40_000) -> GeneratedImage:
    return GeneratedImage(
        data=_png(), cost_microusd=cost_microusd, input_tokens=100, output_tokens=4000
    )


class CoverImageServiceTests(TestCase):
    def setUp(self):
        # The tier's shared spend is cached across tests.
        cache.clear()
        self.user = get_user_model().objects.create_user(
            username="cover@researchhub_test.com",
            password="password",
            email="cover@researchhub_test.com",
        )
        self.client = Mock()
        self.client.generate.return_value = _generated()
        self.storage = Mock()
        self.storage.save.side_effect = lambda key, content: key
        self.storage.url.side_effect = lambda key: f"https://cdn.test/{key}"
        self.enqueue = Mock()
        self.private_storage = Mock()
        self.service = CoverImageService(
            client=self.client,
            storage=self.storage,
            enqueue=self.enqueue,
            private_storage=self.private_storage,
        )

    def _generation(self, **overrides):
        fields = {
            "created_by": self.user,
            "document_type": CoverImageGeneration.DocumentType.GRANT,
            "title": "Epothilone B and anesthetic sensitivity",
            "organization": "Athanatos Foundation",
            "funding_amount_usd": Decimal(23000),
        }
        return CoverImageGeneration.objects.create(**{**fields, **overrides})

    def test_start_records_and_queues_the_request(self):
        # Act
        generation = self.service.start(
            user=self.user,
            document_type="GRANT",
            title="A study",
            funding_amount_usd=Decimal(1000),
        )

        # Assert
        self.assertEqual(generation.status, CoverImageGeneration.Status.PENDING)
        self.assertEqual(generation.created_by, self.user)
        self.enqueue.assert_called_once_with(generation.id)

    def test_batch_cover_does_not_check_or_charge_the_user_budget(self):
        # Arrange
        with patch(
            "research_ai.services.cover_image_service.check_spend_admission",
            side_effect=UsageLimitExceededError("Budget exhausted"),
        ) as admission:
            # Act
            generation = self.service.generate_for_batch(
                user=self.user, document_type="GRANT", title="An imported RFP"
            )

        # Assert
        self.assertEqual(generation.status, CoverImageGeneration.Status.COMPLETED)
        self.assertTrue(generation.image_key)
        admission.assert_not_called()
        self.assertFalse(LLMUsageEvent.objects.exists())
        self.enqueue.assert_not_called()

    def test_batch_square_is_a_text_free_one_to_one_image_for_the_note(self):
        # Arrange
        note = self._note()

        # Act
        generation = self.service.generate_for_batch(
            user=self.user,
            document_type="GRANT",
            title="Thorium Reactors: The Nuclear Fuel That Time Forgot",
            subtitle="Thorium Reactors",
            shape=CoverImageGeneration.Shape.SQUARE,
            note=note,
        )

        # Assert
        self.assertEqual(generation.status, CoverImageGeneration.Status.COMPLETED)
        self.assertEqual(generation.note_id, note.id)
        self.assertTrue(generation.image_key.endswith("/square.jpg"))
        call = self.client.generate.call_args.kwargs
        self.assertEqual(call["aspect_ratio"], "1:1")
        self.assertIn('topic: "Thorium Reactors"', call["prompt"])
        self.assertIn("No text of any kind", call["prompt"])

    def test_banner_is_a_text_free_wide_image(self):
        # Arrange
        generation = self._generation()

        # Act
        self.service.run(generation.id)

        # Assert
        call = self.client.generate.call_args.kwargs
        self.assertEqual(call["aspect_ratio"], "21:9")
        self.assertIn("No text of any kind", call["prompt"])
        self.assertNotIn("Athanatos Foundation", call["prompt"])
        self.assertNotIn("$23K", call["prompt"])

    @override_settings(OPENROUTER_API_KEY="")
    def test_start_queues_the_request_without_an_api_key(self):
        # Arrange
        service = CoverImageService(storage=self.storage, enqueue=self.enqueue)

        # Act
        generation = service.start(
            user=self.user, document_type="GRANT", title="A study"
        )

        # Assert
        self.enqueue.assert_called_once_with(generation.id)

    @override_settings(OPENROUTER_API_KEY="")
    def test_run_without_an_api_key_fails_the_request(self):
        # Arrange
        service = CoverImageService(storage=self.storage, enqueue=self.enqueue)
        generation = self._generation()

        # Act
        service.run(generation.id)

        # Assert
        generation.refresh_from_db()
        self.assertEqual(generation.status, CoverImageGeneration.Status.FAILED)
        self.assertEqual(generation.error, "OpenRouter is not configured")

    def test_start_marks_the_request_failed_when_it_cannot_be_queued(self):
        # Arrange
        self.enqueue.side_effect = ConnectionError("broker down")

        # Act
        with self.assertRaises(CoverImageGenerationEnqueueError):
            self.service.start(user=self.user, document_type="GRANT", title="A study")

        # Assert
        generation = CoverImageGeneration.objects.get()
        self.assertEqual(generation.status, CoverImageGeneration.Status.FAILED)

    def _note(self, *, access=True):
        note, _ = create_note(self.user, organization=None)
        if access:
            Permission.objects.create(
                access_type=ADMIN,
                content_type=ContentType.objects.get_for_model(
                    ResearchhubUnifiedDocument
                ),
                object_id=note.unified_document_id,
                user=self.user,
            )
        return note

    def _chat_logo(self, note):
        conversations = AgentConversationService()
        conversation = conversations.create(user=self.user, workflow="notebook_chat")
        message = conversations.add_human_message(conversation, "Here is our logo")
        logo = make_file(
            self.user,
            message=message,
            filename="logo.png",
            content_type="image/png",
            text="",
            etag='"logo-etag"',
        )
        NoteCoverLogo.objects.create(note=note, file=logo, set_by=self.user)
        return logo

    def test_start_refuses_a_note_the_user_cannot_open(self):
        # Arrange
        note = self._note(access=False)

        # Act / Assert
        with self.assertRaises(CoverImageNoteError):
            self.service.start(
                user=self.user, document_type="GRANT", title="A study", note_id=note.id
            )
        self.assertFalse(CoverImageGeneration.objects.exists())

    def test_start_takes_the_logo_the_notes_chat_recorded(self):
        # Arrange
        note = self._note()
        logo = self._chat_logo(note)

        # Act
        generation = self.service.start(
            user=self.user, document_type="GRANT", title="A study", note_id=note.id
        )

        # Assert
        self.assertEqual(generation.note, note)
        self.assertEqual(generation.logo_file, logo)

    def test_start_for_a_note_without_a_cover_logo_uses_none(self):
        # Arrange
        note = self._note()

        # Act
        generation = self.service.start(
            user=self.user, document_type="GRANT", title="A study", note_id=note.id
        )

        # Assert
        self.assertIsNone(generation.logo_file)

    def test_run_places_the_logo_from_a_scaled_down_reference(self):
        # Arrange
        logo = self._chat_logo(self._note())
        generation = self._generation(logo_file=logo)
        self.private_storage.read.return_value = _png(2048, 512)

        # Act
        self.service.run(generation.id)

        # Assert
        generation.refresh_from_db()
        self.assertEqual(generation.status, CoverImageGeneration.Status.COMPLETED)
        self.private_storage.read.assert_called_once_with(
            logo.storage_key,
            max_bytes=CoverImageService.LOGO_MAX_BYTES,
            if_match='"logo-etag"',
        )
        call = self.client.generate.call_args_list[0].kwargs
        self.assertIn("the provided logo", call["prompt"])
        (reference,) = call["reference_images"]
        prefix = "data:image/png;base64,"
        self.assertTrue(reference.startswith(prefix))
        with Image.open(
            io.BytesIO(base64.b64decode(reference[len(prefix) :]))
        ) as image:
            self.assertEqual(image.size, (1024, 256))

    def test_run_sends_a_transparent_logo_on_a_backing_it_stands_out_against(self):
        cases = {
            (255, 255, 255): CoverImageService.DARK_LOGO_BACKING,
            (20, 20, 20): (255, 255, 255),
        }
        for color, backing in cases.items():
            with self.subTest(color=color):
                # Arrange
                self.client.generate.reset_mock()
                logo = Image.new("RGBA", (40, 20), (0, 0, 0, 0))
                logo.paste((*color, 255), (10, 5, 30, 15))
                upload = io.BytesIO()
                logo.save(upload, format="PNG")
                self.private_storage.read.return_value = upload.getvalue()
                generation = self._generation(logo_file=self._chat_logo(self._note()))

                # Act
                self.service.run(generation.id)

                # Assert
                (reference,) = self.client.generate.call_args.kwargs["reference_images"]
                data = base64.b64decode(reference.split(",", 1)[1])
                with Image.open(io.BytesIO(data)) as image:
                    self.assertEqual(image.convert("RGB").getpixel((0, 0)), backing)
                    self.assertEqual(image.convert("RGB").getpixel((20, 10)), color)

    def test_run_fails_when_the_logo_cannot_be_read(self):
        # Arrange
        generation = self._generation(logo_file=self._chat_logo(self._note()))
        self.private_storage.read.side_effect = ValueError("object exceeds limit")

        # Act
        self.service.run(generation.id)

        # Assert
        generation.refresh_from_db()
        self.assertEqual(generation.status, CoverImageGeneration.Status.FAILED)
        self.client.generate.assert_not_called()

    def test_run_without_a_logo_sends_no_reference(self):
        # Arrange
        generation = self._generation()

        # Act
        self.service.run(generation.id)

        # Assert
        call = self.client.generate.call_args_list[0].kwargs
        self.assertIsNone(call["reference_images"])
        self.assertIn("Never draw a logo", call["prompt"])

    def test_run_generates_and_stores_one_banner(self):
        # Arrange
        generation = self._generation()

        # Act
        self.service.run(generation.id)

        # Assert
        generation.refresh_from_db()
        self.assertEqual(generation.status, CoverImageGeneration.Status.COMPLETED)
        self.client.generate.assert_called_once()
        key = generation.image_key
        self.assertTrue(key.startswith(f"uploads/posts/users/{self.user.id}/"))
        self.assertTrue(key.endswith("/cover.jpg"))
        stored = self.storage.save.call_args_list[0].args[1]
        with Image.open(stored) as image:
            self.assertEqual(image.format, "JPEG")
            self.assertEqual(image.size, (42, 18))

    def test_run_fails_when_no_banner_was_generated(self):
        # Arrange
        generation = self._generation()
        self.client.generate.side_effect = RuntimeError("unavailable")

        # Act
        self.service.run(generation.id)

        # Assert
        generation.refresh_from_db()
        self.assertEqual(generation.status, CoverImageGeneration.Status.FAILED)
        self.assertEqual(generation.image_key, "")
        self.storage.save.assert_not_called()

    def test_run_fails_when_the_banner_cannot_be_stored(self):
        # Arrange
        generation = self._generation()
        self.storage.save.side_effect = OSError("bucket unavailable")

        # Act
        self.service.run(generation.id)

        # Assert
        generation.refresh_from_db()
        self.assertEqual(generation.status, CoverImageGeneration.Status.FAILED)
        self.assertEqual(LLMUsageEvent.objects.get().cost_microusd, 40_000)

    def test_run_skips_a_request_already_claimed(self):
        # Arrange
        generation = self._generation(status=CoverImageGeneration.Status.PROCESSING)

        # Act
        self.service.run(generation.id)

        # Assert
        self.client.generate.assert_not_called()

    def test_run_fails_a_request_queued_too_long_ago(self):
        # Arrange
        generation = self._generation()
        CoverImageGeneration.objects.filter(id=generation.id).update(
            created_date=timezone.now() - CoverImageService.STALE_AFTER * 2
        )

        # Act
        self.service.run(generation.id)

        # Assert
        generation.refresh_from_db()
        self.assertEqual(generation.status, CoverImageGeneration.Status.FAILED)
        self.client.generate.assert_not_called()

    def test_run_charges_the_users_budget_what_openrouter_billed(self):
        # Arrange
        generation = self._generation()

        # Act
        self.service.run(generation.id)

        # Assert
        event = LLMUsageEvent.objects.get(user=self.user)
        self.assertEqual(event.feature, COVER_IMAGE_FEATURE)
        self.assertEqual(event.provider, "openrouter")
        self.assertEqual(event.model, CoverImageService.MODEL)
        self.assertEqual(event.cost_microusd, 40_000)
        self.assertEqual(event.output_tokens, 4000)

    def test_run_charges_an_image_it_cannot_store(self):
        # Arrange
        generation = self._generation()
        self.client.generate.return_value = GeneratedImage(
            data=b"not an image", cost_microusd=40_000
        )

        # Act
        self.service.run(generation.id)

        # Assert
        generation.refresh_from_db()
        self.assertEqual(generation.status, CoverImageGeneration.Status.FAILED)
        self.assertEqual(LLMUsageEvent.objects.get().cost_microusd, 40_000)

    def test_run_charges_nothing_when_no_image_came_back(self):
        # Arrange
        generation = self._generation()
        self.client.generate.side_effect = RuntimeError("unavailable")

        # Act
        self.service.run(generation.id)

        # Assert
        self.assertFalse(LLMUsageEvent.objects.exists())

    def test_generating_spends_dollars_but_takes_no_turns(self):
        # Arrange
        generation = self._generation()

        # Act
        self.service.run(generation.id)
        status = budget_status(self.user)

        # Assert
        self.assertEqual(status.spent_today_microusd, 40_000)
        self.assertEqual(status.turns_used, 0)

    def test_start_is_refused_once_the_daily_budget_is_spent(self):
        # Arrange
        LLMUsageEvent.objects.create(
            user=self.user,
            feature="notebook_chat",
            tier="default",
            provider="openrouter",
            model="m",
            cost_microusd=budget_status(self.user).daily_budget_microusd,
        )

        # Act / Assert
        with self.assertRaises(UsageLimitExceededError):
            self.service.start(user=self.user, document_type="GRANT", title="A study")
        self.assertFalse(CoverImageGeneration.objects.exists())

    def test_start_is_refused_while_too_many_are_generating(self):
        # Arrange
        for _ in range(CoverImageService.MAX_ACTIVE_PER_USER):
            self._generation()

        # Act / Assert
        with self.assertRaises(CoverImageGenerationBusyError):
            self.service.start(user=self.user, document_type="GRANT", title="A study")
        self.enqueue.assert_not_called()

    def test_start_does_not_count_finished_or_lost_requests(self):
        # Arrange
        self._generation(status=CoverImageGeneration.Status.COMPLETED)
        self._generation(status=CoverImageGeneration.Status.FAILED)
        lost = self._generation()
        CoverImageGeneration.objects.filter(id=lost.id).update(
            updated_date=timezone.now() - CoverImageService.STALE_AFTER * 2
        )

        # Act
        generation = self.service.start(
            user=self.user, document_type="GRANT", title="A study"
        )

        # Assert
        self.enqueue.assert_called_once_with(generation.id)

    def test_run_fails_a_request_queued_before_the_budget_was_spent(self):
        # Arrange
        generation = self._generation()
        LLMUsageEvent.objects.create(
            user=self.user,
            feature="notebook_chat",
            tier="default",
            provider="openrouter",
            model="m",
            cost_microusd=budget_status(self.user).daily_budget_microusd,
        )

        # Act
        self.service.run(generation.id)

        # Assert
        generation.refresh_from_db()
        self.assertEqual(generation.status, CoverImageGeneration.Status.FAILED)
        self.client.generate.assert_not_called()

    def test_get_for_user_hides_other_users_requests(self):
        # Arrange
        generation = self._generation()
        other = get_user_model().objects.create_user(
            username="other@researchhub_test.com",
            password="password",
            email="other@researchhub_test.com",
        )

        # Act
        found = self.service.get_for_user(other, generation.id)

        # Assert
        self.assertIsNone(found)

    def test_get_for_user_fails_a_request_whose_worker_was_lost(self):
        # Arrange
        generation = self._generation()
        CoverImageGeneration.objects.filter(id=generation.id).update(
            created_date=timezone.now()
            - CoverImageService.STALE_AFTER
            - timedelta(minutes=1)
        )

        # Act
        found = self.service.get_for_user(self.user, generation.id)

        # Assert
        self.assertEqual(found.status, CoverImageGeneration.Status.FAILED)

    def test_get_for_user_times_a_processing_request_from_its_claim(self):
        # Arrange
        generation = self._generation()
        CoverImageGeneration.objects.filter(id=generation.id).update(
            created_date=timezone.now()
            - CoverImageService.STALE_AFTER
            + timedelta(minutes=1)
        )

        polled = []

        def poll_then_generate(**_):
            # Generating takes long enough that it was created over STALE_AFTER ago.
            CoverImageGeneration.objects.filter(id=generation.id).update(
                created_date=timezone.now()
                - CoverImageService.STALE_AFTER
                - timedelta(minutes=1)
            )
            polled.append(self.service.get_for_user(self.user, generation.id).status)
            return _generated()

        self.client.generate.side_effect = poll_then_generate

        # Act
        self.service.run(generation.id)

        # Assert
        self.assertEqual(polled, [CoverImageGeneration.Status.PROCESSING])
        generation.refresh_from_db()
        self.assertEqual(generation.status, CoverImageGeneration.Status.COMPLETED)

    def test_get_for_user_fails_a_request_whose_worker_was_lost_processing(self):
        # Arrange
        generation = self._generation(status=CoverImageGeneration.Status.PROCESSING)
        CoverImageGeneration.objects.filter(id=generation.id).update(
            updated_date=timezone.now()
            - CoverImageService.STALE_AFTER
            - timedelta(minutes=1)
        )

        # Act
        found = self.service.get_for_user(self.user, generation.id)

        # Assert
        self.assertEqual(found.status, CoverImageGeneration.Status.FAILED)

    def test_run_leaves_a_request_failed_while_it_was_generating_failed(self):
        # Arrange
        generation = self._generation()

        def fail_then_generate(**_):
            self.service._fail(generation, "Cover image generation timed out")
            return _generated()

        self.client.generate.side_effect = fail_then_generate

        # Act
        self.service.run(generation.id)

        # Assert
        generation.refresh_from_db()
        self.assertEqual(generation.status, CoverImageGeneration.Status.FAILED)
        self.assertEqual(generation.image_key, "")

    def test_polling_builds_no_openrouter_client(self):
        # Arrange
        generation = self._generation()

        # Act
        with (
            override_settings(OPENROUTER_API_KEY="key"),
            patch(
                "research_ai.services.cover_image_service.OpenRouterImageClient"
            ) as client_class,
        ):
            service = CoverImageService(storage=self.storage)
            service.get_for_user(self.user, generation.id)

        # Assert
        self.assertTrue(service.configured)
        client_class.assert_not_called()

    def test_public_gives_the_image_url(self):
        # Arrange
        generation = self._generation(
            status=CoverImageGeneration.Status.COMPLETED,
            image_key="uploads/a/cover.jpg",
        )

        # Act
        data = self.service.public(generation)

        # Assert
        self.assertEqual(
            data["image"],
            {
                "key": "uploads/a/cover.jpg",
                "url": "https://cdn.test/uploads/a/cover.jpg",
            },
        )
        self.assertIsNone(data["error"])

    def _grant_note(self):
        note = self._note()
        note.document_type = "GRANT"
        note.title = "  Epothilone B and anesthetic sensitivity "
        note.save(update_fields=["document_type", "title"])
        GrantSettings.objects.create(
            note=note,
            organization="Athanatos Foundation",
            description="Funding mouse studies",
            amount=Decimal(23000),
            currency="USD",
        )
        return note

    def test_generate_for_note_makes_the_banner_the_drafts_cover(self):
        # Arrange
        note = self._grant_note()

        # Act
        generation = self.service.generate_for_note(self.user, note)

        # Assert
        self.assertEqual(generation.status, CoverImageGeneration.Status.COMPLETED)
        self.assertEqual(generation.note, note)
        self.assertEqual(generation.title, "Epothilone B and anesthetic sensitivity")
        self.assertEqual(generation.subtitle, "Funding mouse studies")
        self.assertEqual(generation.organization, "Athanatos Foundation")
        self.assertEqual(generation.funding_amount_usd, Decimal(23000))
        note.refresh_from_db()
        self.assertEqual(note.image, generation.image_key)
        self.assertEqual(note.preview_img, f"https://cdn.test/{generation.image_key}")
        self.enqueue.assert_not_called()

    def test_generate_for_note_uses_the_notes_cover_logo(self):
        # Arrange
        note = self._grant_note()
        logo = self._chat_logo(note)
        self.private_storage.read.return_value = _png(64, 64)

        # Act
        generation = self.service.generate_for_note(self.user, note)

        # Assert
        self.assertEqual(generation.logo_file, logo)
        self.assertEqual(
            len(self.client.generate.call_args.kwargs["reference_images"]), 1
        )

    def test_generate_for_note_keeps_the_cover_when_generation_fails(self):
        # Arrange
        note = self._grant_note()
        note.image = "uploads/old/cover.jpg"
        note.save(update_fields=["image"])
        self.client.generate.side_effect = RuntimeError("unavailable")

        # Act
        generation = self.service.generate_for_note(self.user, note)

        # Assert
        self.assertEqual(generation.status, CoverImageGeneration.Status.FAILED)
        note.refresh_from_db()
        self.assertEqual(note.image, "uploads/old/cover.jpg")

    def test_generate_for_note_is_refused_while_too_many_are_generating(self):
        # Arrange
        note = self._grant_note()
        for _ in range(CoverImageService.MAX_ACTIVE_PER_USER):
            self._generation()

        # Act / Assert
        with self.assertRaises(CoverImageGenerationBusyError):
            self.service.generate_for_note(self.user, note)
        self.client.generate.assert_not_called()

    def test_run_fails_a_request_when_the_budget_cannot_be_checked(self):
        # Arrange
        generation = self._generation()

        # Act
        with patch(
            "research_ai.services.cover_image_service.check_spend_admission",
            side_effect=RuntimeError("cache down"),
        ):
            self.service.run(generation.id)

        # Assert
        generation.refresh_from_db()
        self.assertEqual(generation.status, CoverImageGeneration.Status.FAILED)
        self.client.generate.assert_not_called()

    def test_generate_for_note_is_refused_once_the_daily_budget_is_spent(self):
        # Arrange
        note = self._grant_note()
        LLMUsageEvent.objects.create(
            user=self.user,
            feature="notebook_chat",
            tier="default",
            provider="openrouter",
            model="m",
            cost_microusd=budget_status(self.user).daily_budget_microusd,
        )

        # Act / Assert
        with self.assertRaises(UsageLimitExceededError):
            self.service.generate_for_note(self.user, note)
        self.client.generate.assert_not_called()

    def test_note_cover_text_shows_only_a_dollar_amount(self):
        # Arrange
        note = self._note()
        note.document_type = "PREREGISTRATION"
        note.save(update_fields=["document_type"])
        PreregistrationSettings.objects.create(
            note=note, goal_amount=Decimal(500), goal_currency="RSC"
        )

        # Act
        text = CoverImageService.note_cover_text(note)

        # Assert
        self.assertEqual(
            text, {"document_type": "PREREGISTRATION", "title": note.title}
        )
