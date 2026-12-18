"""Unit tests for the user-selectable model catalog (no network calls)."""

from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from research_ai.services.agent import model_catalog
from research_ai.services.agent.model_capabilities import (
    model_capabilities,
    validate_generation_options,
)
from research_ai.services.agent.model_catalog import (
    available_models,
    default_model_ref,
    supported_model_refs,
    validate_model_ref,
)
from research_ai.services.agent.model_pricing import model_pricing
from research_ai.services.agent.providers import bedrock
from research_ai.services.agent.providers.registry import split_model_ref

# Provider keys live on the workers that run turns, not on the API process
# that serves the catalog, so every assertion below holds with none set.
NO_PROVIDER_CREDENTIALS = {
    "ANTHROPIC_AWS_WORKSPACE_ID": "",
    "AWS_REGION_NAME": "",
    "OPENROUTER_API_KEY": "",
}


@override_settings(**NO_PROVIDER_CREDENTIALS)
class AvailableModelsTests(SimpleTestCase):
    def test_every_catalog_model_has_reviewed_pricing(self):
        # Arrange
        options = model_catalog._CATALOG

        # Act
        unpriced = [
            option.ref
            for option in options
            if model_pricing(*split_model_ref(option.ref)) is None
        ]

        # Assert
        self.assertTrue(options)
        self.assertEqual(unpriced, [], "Add reviewed pricing for every catalog model")

    def test_catalog_refs_have_valid_structure(self):
        # Act
        options = available_models()

        # Assert
        for option in options:
            self.assertRegex(option.ref, r"^[^:\s]+:[^:\s]+$")
            if option.provider == "openrouter":
                self.assertRegex(option.ref, r"^[^:\s]+:[^/:\s]+/[^/:\s]+$")

    def test_every_option_carries_label_and_provider(self):
        # Act
        options = available_models()

        # Assert
        for option in options:
            self.assertTrue(option.label)
            self.assertIn(option.provider, ("bedrock", "claude_platform", "openrouter"))

    def test_every_catalog_model_declares_an_output_ceiling(self):
        # Arrange: both adapters refuse a model whose ceiling is unreviewed, so
        # a catalog entry without one cannot run a turn.
        options = available_models()

        # Act
        unreviewed = [
            option.ref
            for option in options
            if option.capabilities.max_output_tokens is None
        ]

        # Assert
        self.assertTrue(options)
        self.assertEqual(unreviewed, [])

    def test_openrouter_gpt_advertises_reasoning_but_not_temperature(self):
        # Act
        capabilities = model_capabilities("openrouter", "openai/gpt-5.6-terra")

        # Assert
        self.assertIn("high", capabilities.effort)
        self.assertEqual(capabilities.thinking, ("adaptive", "disabled"))
        self.assertFalse(capabilities.temperature)

    def test_new_models_are_selectable_with_reviewed_controls(self):
        # Arrange
        expected = {
            "claude_platform:claude-opus-5-5": ("adaptive",),
            "openrouter:openai/gpt-6.1-sol": ("adaptive",),
            "openrouter:google/gemini-4-neon": ("adaptive",),
            "openrouter:x-ai/grok-4.7": ("adaptive",),
            "openrouter:meta/muse-spark-1.3": ("adaptive",),
            "openrouter:xiaomi/mimo-v2.6-pro": ("adaptive", "disabled"),
            "openrouter:openai/gpt-6-sol": (),
            "openrouter:openai/gpt-6-luna": (),
            "openrouter:qwen/qwen3.8-max-0902": ("adaptive",),
            "openrouter:moonshotai/kimi-k3.1-pro": ("adaptive", "disabled"),
        }

        # Act / Assert
        for ref, thinking in expected.items():
            with self.subTest(ref=ref):
                capabilities = model_capabilities(*split_model_ref(ref))
                self.assertEqual(validate_model_ref(ref), ref)
                self.assertEqual(capabilities.thinking, thinking)
                self.assertIsNotNone(capabilities.max_output_tokens)

    def test_opus_5_5_on_openrouter_requires_thinking_and_omits_temperature(self):
        # Act
        capabilities = model_capabilities("openrouter", "anthropic/claude-opus-5.5")

        # Assert
        self.assertEqual(capabilities.thinking, ("adaptive",))
        self.assertFalse(capabilities.temperature)
        self.assertTrue(capabilities.vision)

    def test_kimi_k3_1_pro_reasoning_toggles_without_temperature(self):
        # Act
        capabilities = model_capabilities("openrouter", "moonshotai/kimi-k3.1-pro")

        # Assert: live-checked 2026-10-26 through OpenRouter.
        self.assertEqual(capabilities.thinking, ("adaptive", "disabled"))
        self.assertIn("none", capabilities.effort)
        self.assertIn("medium", capabilities.effort)
        self.assertFalse(capabilities.temperature)
        self.assertTrue(capabilities.vision)

    def test_gpt6_chat_completions_controls_are_tool_compatible(self):
        # Arrange / Act / Assert
        for model_id in ("openai/gpt-6-sol", "openai/gpt-6-luna"):
            with self.subTest(model_id=model_id):
                capabilities = model_capabilities("openrouter", model_id)
                self.assertEqual(capabilities.effort, ("none",))
                self.assertFalse(capabilities.temperature)

    def test_opus_5_5_requires_adaptive_thinking(self):
        # Act / Assert
        with self.assertRaisesRegex(ValueError, "does not support thinking"):
            validate_generation_options(
                "claude_platform", "claude-opus-5-5", thinking="disabled"
            )

    def test_older_models_are_hidden_but_supported(self):
        # Arrange
        retired = (
            "claude_platform:claude-opus-5",
            "claude_platform:claude-sonnet-5",
            "openrouter:openai/gpt-6-sol",
            "openrouter:openai/gpt-6-luna",
            "openrouter:openai/gpt-5.6-sol",
            "openrouter:openai/gpt-5.6-terra",
            "openrouter:openai/gpt-5.6-luna",
            "openrouter:google/gemini-3.8-flash",
            "openrouter:x-ai/grok-4.6",
            "openrouter:moonshotai/kimi-k3",
            "openrouter:z-ai/glm-5.3-flash",
            "openrouter:deepseek/deepseek-v4-flash-0731",
            "openrouter:deepseek/deepseek-v4-pro-0813",
            "openrouter:qwen/qwen3.8-max-0902",
        )

        # Act
        refs = [option.ref for option in available_models()]

        # Assert: a pinned chat needs its model accepted and its ceiling known.
        self.assertEqual(
            refs,
            [
                "claude_platform:claude-opus-5-5",
                "openrouter:openai/gpt-6.1-sol",
                "openrouter:google/gemini-4-neon",
                "openrouter:x-ai/grok-4.7",
                "openrouter:meta/muse-spark-1.3",
                "openrouter:moonshotai/kimi-k3.1-pro",
                "openrouter:xiaomi/mimo-v2.6-pro",
            ],
        )
        for ref in retired:
            with self.subTest(ref=ref):
                self.assertEqual(validate_model_ref(ref), ref)
                self.assertIsNotNone(
                    model_capabilities(*split_model_ref(ref)).max_output_tokens
                )

    @override_settings(RESEARCH_AI_GENERATOR_PROVIDER="bedrock")
    def test_bedrock_default_is_not_reinserted(self):
        # Act / Assert
        self.assertNotIn(
            default_model_ref(), {option.ref for option in available_models()}
        )

    @override_settings(RESEARCH_AI_GENERATOR_PROVIDER="openrouter")
    def test_openrouter_default_is_not_reinserted(self):
        # Act / Assert
        self.assertNotIn(
            default_model_ref(), {option.ref for option in available_models()}
        )

    @override_settings(RESEARCH_AI_GENERATOR_PROVIDER="bedrock")
    def test_generator_default_outside_the_catalog_is_still_listed(self):
        # Arrange: a new, unreviewed Bedrock default remains visible.
        with patch.object(bedrock, "MODEL_ID", "us.anthropic.claude-sonnet-5"):
            # Act
            options = available_models()

        # Assert
        self.assertEqual(options[0].ref, "bedrock:us.anthropic.claude-sonnet-5")


class CapabilityLookupTests(SimpleTestCase):
    def test_bedrock_haiku_carries_sampling_and_its_own_ceiling(self):
        # Act: the Converse adapter takes prefixed ids and exposes sampling only.
        capabilities = model_capabilities(
            "bedrock", "us.anthropic.claude-haiku-4-5-20251001-v1:0"
        )

        # Assert
        self.assertTrue(capabilities.temperature)
        self.assertEqual(capabilities.effort, ())
        self.assertEqual(capabilities.thinking, ())
        self.assertEqual(capabilities.max_output_tokens, 64_000)

    def test_platform_decorations_resolve_to_the_same_model(self):
        # Arrange: dated snapshots and OpenRouter variant tags name one model.
        decorated = (
            ("claude_platform", "claude-haiku-4-5-20251001", 64_000),
            ("claude_platform", "claude-opus-4-5-20251101", 64_000),
            ("openrouter", "deepseek/deepseek-v4-pro-0813:free", 384_000),
        )

        # Act / Assert
        for provider, model_id, ceiling in decorated:
            with self.subTest(model_id=model_id):
                capabilities = model_capabilities(provider, model_id)
                self.assertEqual(capabilities.max_output_tokens, ceiling)

    def test_an_id_that_merely_contains_a_reviewed_id_is_unreviewed(self):
        # Arrange: a longer id is a different model, not the one it contains.
        near_misses = (
            ("claude_platform", "claude-opus-50"),
            ("claude_platform", "claude-haiku-4-50"),
            ("openrouter", "openai/gpt-5.6-sol-next"),
        )

        # Act / Assert
        for provider, model_id in near_misses:
            with self.subTest(model_id=model_id):
                self.assertIsNone(
                    model_capabilities(provider, model_id).max_output_tokens
                )

    def test_glm_flash_requires_reasoning(self):
        # Act
        capabilities = model_capabilities("openrouter", "z-ai/glm-5.3-flash")

        # Assert
        self.assertEqual(capabilities.effort, ("low", "high", "max"))
        self.assertEqual(capabilities.thinking, ("adaptive",))
        self.assertEqual(capabilities.max_output_tokens, 131_072)


@override_settings(**NO_PROVIDER_CREDENTIALS)
class ValidateModelRefTests(SimpleTestCase):
    @override_settings(RESEARCH_AI_GENERATOR_PROVIDER="bedrock")
    def test_unpriced_configured_default_cannot_be_selected(self):
        # Arrange
        default = default_model_ref()

        # Act / Assert
        with self.assertRaisesMessage(ValueError, "has no reviewed pricing"):
            validate_model_ref(default)

    def test_no_selection_returns_none(self):
        # Act / Assert
        self.assertIsNone(validate_model_ref(None))
        self.assertIsNone(validate_model_ref(""))
        self.assertIsNone(validate_model_ref("   "))

    def test_catalog_ref_is_returned_canonical(self):
        # Act / Assert
        self.assertEqual(
            validate_model_ref("claude_platform:claude-opus-5-5"),
            "claude_platform:claude-opus-5-5",
        )

    def test_bare_ref_canonicalizes_onto_generator_provider(self):
        # Act / Assert
        self.assertEqual(
            validate_model_ref("claude-opus-5-5"), "claude_platform:claude-opus-5-5"
        )

    def test_unknown_model_is_rejected(self):
        # Act / Assert
        with self.assertRaises(ValueError):
            validate_model_ref("openrouter:acme/totally-made-up")


class ValidateGenerationOptionsTests(SimpleTestCase):
    def test_temperature_requires_disabled_thinking_on_claude_4_6(self):
        # Act / Assert
        with self.assertRaisesRegex(ValueError, "requires thinking='disabled'"):
            validate_generation_options(
                "claude_platform",
                "claude-opus-4-6",
                temperature=0.4,
            )

    def test_openrouter_rejects_conflicting_reasoning_controls(self):
        # Act / Assert
        with self.assertRaisesRegex(ValueError, "cannot combine"):
            validate_generation_options(
                "openrouter",
                "openai/gpt-5.6-sol",
                effort="high",
                thinking="disabled",
            )


class VisionCapabilityTests(SimpleTestCase):
    def test_supported_models_report_whether_they_take_images(self):
        # Act
        vision = {
            ref: model_capabilities(*split_model_ref(ref)).vision
            for ref in supported_model_refs()
        }

        # Assert: only the DeepSeek models are text-only.
        self.assertEqual(
            sorted(ref for ref, sees in vision.items() if not sees),
            [
                "openrouter:deepseek/deepseek-v4-flash-0731",
                "openrouter:deepseek/deepseek-v4-pro-0813",
            ],
        )

    def test_an_unreviewed_model_is_treated_as_text_only(self):
        # Act / Assert
        self.assertFalse(model_capabilities("openrouter", "acme/unknown").vision)
        self.assertFalse(model_capabilities("bedrock", "us.meta.llama4").vision)

    def test_the_bedrock_default_takes_images(self):
        # Act / Assert
        self.assertTrue(model_capabilities("bedrock", bedrock.MODEL_ID).vision)

    def test_vision_stays_out_of_the_generation_controls_payload(self):
        # Act
        payload = model_capabilities("claude_platform", "claude-opus-5-5").as_dict()

        # Assert
        self.assertEqual(sorted(payload), ["effort", "temperature", "thinking"])
