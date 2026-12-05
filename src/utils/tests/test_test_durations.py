import contextlib
import io
import json
import os
import tempfile
import unittest

from utils import test_durations
from utils.test_durations import COMMENT_MARKER, render_comment, render_summary


def _report(tests, ceiling=15):
    return {"total": sum(tests.values()), "ceiling": ceiling, "tests": tests}


def _rows(markdown):
    """The table rows of ``markdown`` as lists of cell text, without headers."""
    rows = [
        [cell.strip() for cell in line.strip("|").split("|")]
        for line in markdown.splitlines()
        if line.startswith("| `")
    ]
    return rows


class RenderSummaryTests(unittest.TestCase):
    def test_lists_the_slowest_25_tests_and_the_total(self):
        # Arrange: 30 tests taking 1 to 30 seconds.
        report = _report(
            {f"app.tests.Case.test_{n:02}": float(n) for n in range(1, 31)}
        )

        # Act
        summary = render_summary(report)

        # Assert
        rows = _rows(summary)
        self.assertEqual(len(rows), 25)
        self.assertEqual(rows[0], ["`app.tests.Case.test_30`", "30.00 s"])
        self.assertEqual(rows[-1], ["`app.tests.Case.test_06`", "6.00 s"])
        self.assertIn("30 tests, 465.00 s in total", summary)

    def test_says_how_many_tests_are_over_the_ceiling(self):
        # Arrange
        report = _report({"a.test_slow": 20.0, "a.test_quick": 1.0}, ceiling=15)

        # Act
        summary = render_summary(report)

        # Assert
        self.assertIn("1 test(s) over the 15 s ceiling", summary)

    def test_does_not_mention_the_ceiling_when_no_test_is_over_it(self):
        # Arrange
        reports = [
            _report({"a.test_quick": 1.0}, ceiling=15),
            _report({"a.test_slow": 100.0}, ceiling=0),
        ]

        for report in reports:
            with self.subTest(ceiling=report["ceiling"]):
                # Act
                summary = render_summary(report)

                # Assert
                self.assertNotIn("ceiling", summary)

    def test_says_so_when_nothing_was_recorded(self):
        # Act
        summary = render_summary(None)

        # Assert
        self.assertIn("No test durations were recorded", summary)


class RenderCommentTests(unittest.TestCase):
    def test_starts_with_the_marker_the_workflow_looks_for(self):
        # Act
        comments = [
            render_comment(None, None),
            render_comment(_report({"a.test_a": 1.0}), None),
            render_comment(_report({"a.test_a": 1.0}), _report({"a.test_a": 1.0})),
        ]

        # Assert
        for comment in comments:
            self.assertTrue(comment.startswith(COMMENT_MARKER + "\n"), comment)

    def test_lists_the_tests_the_run_adds_slowest_first(self):
        # Arrange
        baseline = _report({"a.test_old": 1.0})
        report = _report({"a.test_old": 1.0, "a.test_new": 0.5, "a.test_newer": 2.5})

        # Act
        comment = render_comment(report, baseline)

        # Assert
        self.assertIn("**New tests (2):** 3.00 s in total", comment)
        self.assertEqual(
            _rows(comment),
            [["`a.test_newer`", "2.50 s"], ["`a.test_new`", "0.50 s"]],
        )

    def test_lists_only_the_50_slowest_new_tests(self):
        # Arrange
        report = _report({f"a.test_{n:02}": float(n) for n in range(1, 61)})

        # Act
        comment = render_comment(report, _report({}))

        # Assert
        rows = _rows(comment)
        self.assertEqual(len(rows), 50)
        self.assertEqual(rows[-1][0], "`a.test_11`")
        self.assertIn("**New tests (60):**", comment)
        self.assertIn("and 10 faster ones", comment)

    def test_a_slower_test_is_more_than_a_second_and_twice_its_baseline(self):
        # Arrange
        baseline = _report(
            {
                "a.test_doubled_and_a_second": 1.5,
                "a.test_a_second_but_not_doubled": 5.0,
                "a.test_doubled_but_not_a_second": 0.1,
                "a.test_exactly_at_both": 1.0,
                "a.test_faster": 9.0,
            }
        )
        report = _report(
            {
                "a.test_doubled_and_a_second": 4.5,
                "a.test_a_second_but_not_doubled": 9.0,
                "a.test_doubled_but_not_a_second": 0.9,
                "a.test_exactly_at_both": 2.0,
                "a.test_faster": 1.0,
            }
        )

        # Act
        comment = render_comment(report, baseline)

        # Assert
        self.assertIn("**Slower tests (1):**", comment)
        self.assertEqual(
            _rows(comment),
            [["`a.test_doubled_and_a_second`", "1.50 s", "4.50 s", "3.0x"]],
        )
        self.assertIn("**New tests:** none", comment)

    def test_gives_the_change_in_total_against_the_baseline(self):
        # Arrange
        baseline = _report({"a.test_a": 40.0, "a.test_b": 60.0})
        report = _report({"a.test_a": 40.0, "a.test_b": 60.5, "a.test_c": 4.5})

        # Act
        comment = render_comment(report, baseline, baseline_ref="0123456789abcdef")

        # Assert
        self.assertIn(
            "Total: 105.00 s, +5.00 s (+5.0%) against `main` at 0123456 (100.00 s)",
            comment,
        )

    def test_says_so_when_nothing_is_slower(self):
        # Arrange
        report = _report({"a.test_a": 1.0})

        # Act
        comment = render_comment(report, report)

        # Assert
        self.assertIn("**Slower tests:** none", comment)
        self.assertIn("Total: 1.00 s, +0.00 s (+0.0%) against `main` (1.00 s)", comment)

    def test_without_a_baseline_says_so_and_lists_the_slowest_tests(self):
        # Arrange
        report = _report({f"a.test_{n:02}": float(n) for n in range(1, 31)})

        # Act
        comment = render_comment(report, None)

        # Assert
        self.assertIn("No baseline from `main` was found", comment)
        self.assertIn("30 tests, 465.00 s in total", comment)
        rows = _rows(comment)
        self.assertEqual(len(rows), 25)
        self.assertEqual(rows[0], ["`a.test_30`", "30.00 s"])

    def test_says_how_many_tests_are_over_the_ceiling(self):
        # Arrange
        report = _report({"a.test_slow": 20.0}, ceiling=15)

        # Act
        comment = render_comment(report, report)

        # Assert
        self.assertIn("1 test(s) over the 15 s ceiling", comment)


class CommandLineTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name

    def _write(self, name, content):
        path = os.path.join(self.directory, name)
        with open(path, "w") as file:
            file.write(content)
        return path

    def _run(self, *argv):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            test_durations.main(list(argv))
        return stdout.getvalue()

    def test_summary_reads_the_file_the_runner_writes(self):
        # Arrange
        path = self._write("durations.json", json.dumps(_report({"a.test_a": 2.0})))

        # Act
        output = self._run("summary", path)

        # Assert
        self.assertEqual(output, render_summary(_report({"a.test_a": 2.0})))

    def test_comment_compares_with_the_baseline_file(self):
        # Arrange
        path = self._write("durations.json", json.dumps(_report({"a.test_a": 2.0})))
        baseline = self._write("baseline.json", json.dumps(_report({})))

        # Act
        output = self._run(
            "comment", path, "--baseline", baseline, "--baseline-ref", "0123456789"
        )

        # Assert
        self.assertIn("**New tests (1):**", output)
        self.assertIn("`main` at 0123456", output)

    def test_a_missing_or_unreadable_baseline_counts_as_no_baseline(self):
        # Arrange
        path = self._write("durations.json", json.dumps(_report({"a.test_a": 2.0})))
        baselines = [
            os.path.join(self.directory, "missing.json"),
            self._write("broken.json", "{not json"),
            self._write("other.json", json.dumps(["not", "a", "report"])),
        ]

        for baseline in baselines:
            with self.subTest(baseline=os.path.basename(baseline)):
                # Act
                output = self._run("comment", path, "--baseline", baseline)

                # Assert
                self.assertIn("No baseline from `main` was found", output)

    def test_a_missing_durations_file_is_reported_not_raised(self):
        # Arrange
        path = os.path.join(self.directory, "missing.json")

        # Act
        summary = self._run("summary", path)
        comment = self._run("comment", path)

        # Assert
        self.assertIn("No test durations were recorded", summary)
        self.assertIn("No test durations were recorded", comment)
