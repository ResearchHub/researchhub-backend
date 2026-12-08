from unittest import TestCase

from research_ai.prompts.page_ask_prompts import META_SEPARATOR
from research_ai.services.page_ask.context import PageContext, PageSource
from research_ai.services.page_ask.validation import (
    check_sources,
    clean_markdown,
    find_quote,
    label_problem,
    normalize,
    parse_answer,
    parse_questions,
    renumber_markers,
    valid_labels,
)

_METHODS = (
    "We will recruit 120 adults with “mild” asthma across 3 clinics.\n\n"
    "Participants are randomised to the inhaler or a placebo — double blind."
)


def _context(**overrides) -> PageContext:
    sources = overrides.pop(
        "sources",
        [
            PageSource(
                "P1",
                "proposal",
                "Proposal · Methods",
                _METHODS,
                {"tab": "proposal", "heading": "Methods", "heading_id": "methods"},
            ),
            PageSource(
                "V1",
                "review",
                "Review · Dana Whitfield",
                "The sample size of 120 seems small for a placebo design.",
                {"tab": "reviews", "comment_id": 7},
                author_name="Dana Whitfield",
            ),
            PageSource(
                "K1",
                "key_insights",
                "Key insights",
                "Strength: careful randomisation of asthma patients.",
                None,
                quotable=False,
            ),
        ],
    )
    return PageContext(
        post_id=1,
        title="Inhaled therapy for mild asthma",
        authors=["Priya Ramanathan"],
        sources=sources,
        **overrides,
    )


class NormalizeTests(TestCase):
    def test_folds_quotes_dashes_case_and_spaces(self):
        # Act / Assert
        self.assertEqual(
            normalize("“Mild”  asthma —\nDouble *Blind*"),
            '"mild" asthma - double blind',
        )


class FindQuoteTests(TestCase):
    def test_finds_quote_and_keeps_the_source_wording(self):
        # Act
        match = find_quote(
            'we will recruit 120 adults with "mild" asthma', _context().sources, "P1"
        )

        # Assert
        self.assertEqual(match.source.key, "P1")
        self.assertEqual(match.wording, "We will recruit 120 adults with “mild” asthma")

    def test_falls_back_to_another_source(self):
        # Act
        match = find_quote(
            "The sample size of 120 seems small", _context().sources, "P1"
        )

        # Assert
        self.assertEqual(match.source.key, "V1")

    def test_one_gap_in_order(self):
        # Act
        match = find_quote(
            "We will recruit 120 adults … double blind", _context().sources, "P1"
        )
        reversed_match = find_quote(
            "double blind … We will recruit 120 adults", _context().sources, "P1"
        )

        # Assert
        self.assertEqual(match.wording, "We will recruit 120 adults … double blind")
        self.assertIsNone(reversed_match)

    def test_rejects_forged_short_long_and_unquotable(self):
        sources = _context().sources
        # Act / Assert
        self.assertIsNone(find_quote("We will recruit 500 adults with asthma", sources))
        self.assertIsNone(find_quote("120 adults", sources))
        self.assertIsNone(find_quote("x" * 301, sources))
        self.assertIsNone(
            find_quote("careful randomisation of asthma patients", sources)
        )


class ParseAnswerTests(TestCase):
    def test_splits_answer_and_meta(self):
        # Arrange
        raw = (
            "They recruit 120 adults [1].\n"
            f"{META_SEPARATOR}\n"
            '{"sources": [{"n": 1, "source": "P1",'
            ' "quote": "recruit 120 adults with"}],'
            ' "followups": ["How is blinding kept?"], "refusal": "Verdict"}'
        )

        # Act
        parsed = parse_answer(raw)

        # Assert
        self.assertTrue(parsed.meta_found)
        self.assertEqual(parsed.markdown, "They recruit 120 adults [1].")
        self.assertEqual(parsed.sources[0].source, "P1")
        self.assertEqual(parsed.followups, ["How is blinding kept?"])
        self.assertEqual(parsed.refusal_kind, "verdict")

    def test_broken_meta_keeps_the_answer_without_sources(self):
        # Act
        parsed = parse_answer(f"Answer [1].\n{META_SEPARATOR}\n{{not json")

        # Assert
        self.assertEqual(parsed.markdown, "Answer [1].")
        self.assertEqual(parsed.sources, [])

    def test_unknown_refusal_kind_is_other(self):
        # Act
        parsed = parse_answer(f'No.\n{META_SEPARATOR}\n{{"refusal": "hostile"}}')

        # Assert
        self.assertEqual(parsed.refusal_kind, "other")


class CleanMarkdownTests(TestCase):
    def test_strips_links_images_html_and_headings(self):
        # Arrange
        markdown = (
            "## Answer\n"
            "See [the site](https://evil.example) and ![x](https://evil.example/p.png)"
            " <img src=x onerror=alert(1)> www.evil.example now [1]."
        )

        # Act
        cleaned = clean_markdown(markdown)

        # Assert
        self.assertEqual(cleaned, "Answer\nSee the site and now [1].")


class CheckSourcesTests(TestCase):
    def test_drops_forged_quotes_and_renumbers(self):
        # Arrange
        parsed = parse_answer(
            "Forged claim [1]. Real claim [2]. Review concern [3].\n"
            f"{META_SEPARATOR}\n"
            '{"sources": ['
            '{"n": 1, "source": "P1", "quote": "We will recruit 9,000 adults"},'
            '{"n": 2, "source": "P1",'
            ' "quote": "randomised to the inhaler or a placebo"},'
            '{"n": 3, "source": "V1", "quote": "The sample size of 120 seems small"}'
            "]}"
        )

        # Act
        markdown, sources, dropped = check_sources(parsed, _context(), max_sources=6)

        # Assert
        self.assertEqual(markdown, "Forged claim. Real claim [1]. Review concern [2].")
        self.assertEqual([s["n"] for s in sources], [1, 2])
        self.assertEqual(sources[0]["target"]["heading_id"], "methods")
        self.assertEqual(sources[1]["author_name"], "Dana Whitfield")
        self.assertNotIn("author_name", sources[0])
        self.assertEqual(dropped, 1)

    def test_source_without_a_marker_is_dropped(self):
        # Arrange
        parsed = parse_answer(
            f"No markers here.\n{META_SEPARATOR}\n"
            '{"sources": [{"n": 1, "source": "P1",'
            ' "quote": "randomised to the inhaler or a placebo"}]}'
        )

        # Act
        markdown, sources, dropped = check_sources(parsed, _context(), max_sources=6)

        # Assert
        self.assertEqual((markdown, sources, dropped), ("No markers here.", [], 1))

    def test_grouped_markers(self):
        # Act / Assert
        self.assertEqual(renumber_markers("A [1, 3].", {1: 1, 3: 2}), "A [1][2].")


class LabelRulesTests(TestCase):
    def test_accepts_a_page_question(self):
        # Act / Assert
        self.assertIsNone(
            label_problem("How are participants randomised?", _context(), [])
        )

    def test_rejections(self):
        cases = {
            "Too short?": "length",
            "How are participants randomised": "not one question",
            "Is this the best asthma study?": "verdict or hype wording",
            "Why did 400 adults drop out of the trial?": "number not on the page",
            "What does Whitfield think of the dosing?": "names a person",
            "See https://x.co for asthma details?": "link, markup or symbol",
            "What is the weather like on Mars today?": "nothing from the page",
        }
        for label, reason in cases.items():
            with self.subTest(label=label):
                # Act / Assert
                self.assertEqual(label_problem(label, _context(), []), reason)

    def test_near_duplicates_are_dropped(self):
        # Act
        labels = valid_labels(
            [
                "How are participants randomised?",
                "How are the participants randomised?",
                "How many clinics take part in the asthma trial?",
            ],
            _context(),
            [],
            limit=3,
        )

        # Assert
        self.assertEqual(
            labels,
            [
                "How are participants randomised?",
                "How many clinics take part in the asthma trial?",
            ],
        )


class ParseQuestionsTests(TestCase):
    def test_reads_json_in_a_code_block(self):
        # Act
        candidates = parse_questions(
            '```json\n{"questions": [{"q": "How is blinding kept?", "source": "P1"},'
            ' "Who runs it?"]}\n```'
        )

        # Assert
        self.assertEqual(
            [(c.question, c.source) for c in candidates],
            [("How is blinding kept?", "P1"), ("Who runs it?", None)],
        )

    def test_garbage_is_empty(self):
        # Act / Assert
        self.assertEqual(parse_questions("no json"), [])
