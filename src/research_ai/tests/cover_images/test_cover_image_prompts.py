import random
from unittest import TestCase

from research_ai.prompts.cover_image_prompts import CoverImagePrompts


class BuildCoverImagePromptsTests(TestCase):
    def test_banner_illustrates_the_topic_and_writes_no_text(self):
        # Act
        prompt = CoverImagePrompts.build(
            document_type="GRANT",
            title="Epothilone B and anesthetic sensitivity",
            topic="Independent replication in rodents & Tetrahymena",
        )

        # Assert
        self.assertIn("request for proposals", prompt)
        self.assertIn(
            'topic: "Independent replication in rodents & Tetrahymena"', prompt
        )
        self.assertIn('title: "Epothilone B and anesthetic sensitivity"', prompt)
        self.assertIn("No text of any kind", prompt)
        self.assertNotIn("REQUEST FOR PROPOSALS", prompt)
        self.assertNotIn("in funding", prompt)

    def test_banner_falls_back_to_the_title_without_a_topic(self):
        # Act
        prompt = CoverImagePrompts.build(
            document_type="PREREGISTRATION", title="Sinkholes and the ground"
        )

        # Assert
        self.assertIn("research proposal", prompt)
        self.assertIn('topic: "Sinkholes and the ground"', prompt)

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

    def test_without_a_logo_never_asks_for_one(self):
        # Act
        prompt = CoverImagePrompts.build(document_type="GRANT", title="A study")

        # Assert
        self.assertIn("Never draw a logo", prompt)
        self.assertNotRegex(prompt, r"(?i)\barcs?\b")

    def test_with_a_logo_asks_to_reproduce_it_exactly(self):
        # Act
        prompt = CoverImagePrompts.build(
            document_type="GRANT", title="A study", has_logo=True
        )

        # Assert
        self.assertIn("the provided logo sits on the right", prompt)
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

    def test_art_direction_never_mentions_text_colour(self):
        # Arrange
        palettes = set()

        # Act
        for seed in range(40):
            prompt = CoverImagePrompts.build_square(
                title="A study", rng=random.Random(seed)
            )
            palettes.update(p for p in CoverImagePrompts.PALETTES if p in prompt)

        # Assert
        self.assertGreater(len(palettes), 1)
        for palette in palettes:
            self.assertNotIn("text", palette)
