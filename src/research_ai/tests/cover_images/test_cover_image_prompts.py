import random
from decimal import Decimal
from unittest import TestCase

from research_ai.prompts.cover_image_prompts import CoverImagePrompts


class FormatUsdCompactTests(TestCase):
    def test_formats_amounts_compactly(self):
        cases = {
            Decimal(900): "$900",
            Decimal(23000): "$23K",
            Decimal(12500): "$12.5K",
            Decimal(1500000): "$1.5M",
            Decimal(2000000): "$2M",
        }
        for amount, expected in cases.items():
            with self.subTest(amount=amount):
                # Act
                formatted = CoverImagePrompts.format_usd_compact(amount)

                # Assert
                self.assertEqual(formatted, expected)


class BuildCoverImagePromptsTests(TestCase):
    def test_rfp_prompt_shows_label_title_funding_subtitle_and_organization(self):
        # Act
        prompt = CoverImagePrompts.build(
            document_type="GRANT",
            title="Epothilone B and anesthetic sensitivity",
            subtitle="Independent replication in rodents & Tetrahymena",
            organization="Athanatos Foundation",
            funding_amount_usd=Decimal(23000),
        )

        # Assert
        self.assertIn('"REQUEST FOR PROPOSALS"', prompt)
        self.assertIn('"Epothilone B and anesthetic sensitivity"', prompt)
        self.assertIn('"Up to $23K in funding"', prompt)
        self.assertIn('"Independent replication in rodents & Tetrahymena"', prompt)
        self.assertIn('"Athanatos Foundation"', prompt)

    def test_proposal_prompt_asks_for_funding_without_an_organization(self):
        # Act
        prompt = CoverImagePrompts.build(
            document_type="PREREGISTRATION",
            title="A study",
            funding_amount_usd=Decimal(5000),
        )

        # Assert
        self.assertIn('"RESEARCH PROPOSAL"', prompt)
        self.assertIn('"Seeking $5K in funding"', prompt)
        self.assertNotIn("organization name", prompt)

    def test_leaves_out_missing_funding_and_a_long_subtitle(self):
        # Act
        prompt = CoverImagePrompts.build(
            document_type="GRANT",
            title="A study",
            subtitle="x" * (CoverImagePrompts.MAX_SUBTITLE_CHARS + 1),
        )

        # Assert
        self.assertNotIn("in funding", prompt)
        self.assertNotIn("subtitle", prompt)

    def test_user_text_cannot_break_out_of_its_quotes(self):
        # Act
        prompt = CoverImagePrompts.build(
            document_type="GRANT", title='The "best"\nstudy {title}'
        )

        # Assert
        self.assertIn("\"The 'best' study {title}\"", prompt)

    def test_leaves_the_colors_to_the_model(self):
        for seed in range(50):
            with self.subTest(seed=seed):
                # Act
                prompt = CoverImagePrompts.build(
                    document_type="GRANT",
                    title="A study",
                    rng=random.Random(seed),
                )

                # Assert
                self.assertNotRegex(prompt, r"#[0-9A-Fa-f]{6}")
                for color in ("gold", "white", "charcoal", "black", "navy"):
                    self.assertNotIn(color, prompt.lower())

    def test_each_banner_gets_an_art_direction_of_its_own(self):
        # Act
        prompts = {
            CoverImagePrompts.build(
                document_type="GRANT", title="A study", rng=random.Random(seed)
            )
            for seed in range(20)
        }

        # Assert
        self.assertGreater(len(prompts), 1)

    def test_the_same_pick_gives_the_same_prompt(self):
        # Act
        first, second = (
            CoverImagePrompts.build(
                document_type="GRANT", title="A study", rng=random.Random(7)
            )
            for _ in range(2)
        )

        # Assert
        self.assertEqual(first, second)

    def test_with_a_logo_the_palette_is_left_to_suit_it(self):
        for seed in range(20):
            with self.subTest(seed=seed):
                # Act
                prompt = CoverImagePrompts.build(
                    document_type="GRANT",
                    title="A study",
                    has_logo=True,
                    rng=random.Random(seed),
                )

                # Assert
                for palette in CoverImagePrompts.PALETTES:
                    self.assertNotIn(palette, prompt)

    def test_never_asks_for_an_organization_logo(self):
        for organization in ("Athanatos Foundation", ""):
            with self.subTest(organization=organization):
                # Act
                prompt = CoverImagePrompts.build(
                    document_type="GRANT", title="A study", organization=organization
                )

                # Assert
                self.assertIn("Never draw a logo", prompt)
                self.assertNotRegex(prompt, r"(?i)\barcs?\b")

    def test_with_a_logo_asks_to_reproduce_it_exactly(self):
        # Act
        prompt = CoverImagePrompts.build(
            document_type="GRANT",
            title="A study",
            organization="Athanatos Foundation",
            has_logo=True,
        )

        # Assert
        self.assertIn("the provided logo, reproduced exactly", prompt)
        self.assertIn("Reproduce it faithfully", prompt)
        self.assertNotIn("Never draw a logo", prompt)


class BuildSquarePromptTests(TestCase):
    def test_square_prompt_names_the_topic_and_forbids_text_and_logos(self):
        # Act
        prompt = CoverImagePrompts.build_square(
            title='Thorium Reactors: The "Nuclear Fuel" That Time Forgot',
            topic="Thorium Reactors",
        )

        # Assert
        self.assertIn('topic: "Thorium Reactors"', prompt)
        self.assertIn("The 'Nuclear Fuel' That Time Forgot", prompt)
        self.assertIn("No text of any kind", prompt)
        self.assertIn("Never draw a logo", prompt)
        self.assertNotIn("REQUEST FOR PROPOSALS", prompt)

    def test_square_prompt_falls_back_to_the_title_without_a_topic(self):
        # Act
        prompt = CoverImagePrompts.build_square(title="Sinkholes and the ground")

        # Assert
        self.assertIn('topic: "Sinkholes and the ground"', prompt)

    def test_square_art_direction_never_mentions_text_colour(self):
        # Arrange
        palettes = set()

        # Act
        for seed in range(40):
            prompt = CoverImagePrompts.build_square(
                title="A study", rng=random.Random(seed)
            )
            palettes.update(p for p in CoverImagePrompts.SQUARE_PALETTES if p in prompt)

        # Assert
        self.assertGreater(len(palettes), 1)
        for palette in palettes:
            self.assertNotIn("text", palette)
