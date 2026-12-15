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
    def test_nothing_to_report_posts_no_comment(self):
        # Arrange: fast new tests, a faster test and one slower by too little.
        baseline = _report({"a.test_same": 2.0, "a.test_faster": 9.0, "a.test_b": 5.0})
        report = _report(
            {
                "a.test_same": 2.0,
                "a.test_faster": 1.0,
                "a.test_b": 9.0,
                "a.test_new": 0.9,
                "a.test_new_at_the_line": 1.0,
            }
        )

        # Act
        comment = render_comment(report, baseline, baseline_ref="0123456789")

        # Assert
        self.assertEqual(comment, "")

    def test_nothing_to_report_turns_an_existing_comment_into_one_line(self):
        # Arrange
        baseline = _report({"a.test_same": 2.0})
        report = _report({"a.test_same": 2.0, "a.test_new": 0.9})

        # Act
        comment = render_comment(report, baseline, existing=True)

        # Assert: the marker, so the next run finds it, and one visible line.
        marker, line = comment.splitlines()
        self.assertEqual(marker, COMMENT_MARKER)
        self.assertIn("no new test over 1 s and no test slower than on `main`", line)
        self.assertNotIn("a.test", comment)

    def test_a_new_test_over_a_second_is_listed(self):
        # Arrange
        baseline = _report({"a.test_old": 1.0})
        report = _report({"a.test_old": 1.0, "a.test_new": 1.5, "a.test_newer": 2.5})

        for existing in (False, True):
            with self.subTest(existing=existing):
                # Act
                comment = render_comment(report, baseline, existing=existing)

                # Assert
                self.assertTrue(comment.startswith(COMMENT_MARKER + "\n"))
                self.assertIn("**New tests over 1 s (2):**", comment)
                self.assertEqual(
                    _rows(comment),
                    [["`a.test_newer`", "2.50 s"], ["`a.test_new`", "1.50 s"]],
                )
                self.assertNotIn("more under", comment)
                self.assertIn("**Slower tests:** none", comment)

    def test_fast_new_tests_are_only_counted(self):
        # Arrange: one slow new test among 28 fast ones.
        fast = {f"a.test_fast_{n:02}": 0.01 * n for n in range(1, 29)}
        report = _report({"a.test_old": 1.0, "a.test_slow": 3.0, **fast})

        # Act
        comment = render_comment(report, _report({"a.test_old": 1.0}))

        # Assert
        self.assertEqual(_rows(comment), [["`a.test_slow`", "3.00 s"]])
        self.assertIn("…and 28 more under 1 s.", comment)
        self.assertNotIn("test_fast", comment)

    def test_fast_new_tests_beside_a_slower_test_are_only_counted(self):
        # Arrange
        baseline = _report({"a.test_old": 1.0})
        report = _report({"a.test_old": 4.0, "a.test_new": 0.5})

        # Act
        comment = render_comment(report, baseline)

        # Assert
        self.assertIn("**New tests:** 1, none over 1 s", comment)
        self.assertEqual(len(_rows(comment)), 1)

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
        comment = render_comment(report, baseline, baseline_ref="0123456789abcdef")

        # Assert
        self.assertIn("**Slower tests (1):**", comment)
        self.assertEqual(
            _rows(comment),
            [["`a.test_doubled_and_a_second`", "1.50 s", "4.50 s", "3.0x"]],
        )
        self.assertIn("**New tests:** none", comment)
        self.assertIn("Compared with `main` at 0123456.", comment)

    def test_a_test_over_the_ceiling_is_listed_even_when_it_is_not_new_or_slower(self):
        # Arrange: 14 to 16 seconds is neither new nor twice as slow.
        baseline = _report({"a.test_slow": 14.0})
        report = _report({"a.test_slow": 16.0}, ceiling=15)

        # Act
        comment = render_comment(report, baseline)

        # Assert
        self.assertIn("**Over the 15 s ceiling (1):** these fail the run", comment)
        self.assertEqual(_rows(comment), [["`a.test_slow`", "16.00 s"]])

    def test_the_total_is_left_to_the_job_summary(self):
        # Arrange
        baseline = _report({"a.test_a": 40.0})
        reports = [
            (_report({"a.test_a": 40.0, "a.test_new": 4.5}), baseline, False),
            (_report({"a.test_a": 40.0}), baseline, True),
            (_report({"a.test_a": 40.0}), None, False),
        ]

        for report, against, existing in reports:
            with self.subTest(baseline=against is not None, existing=existing):
                # Act
                comment = render_comment(report, against, existing=existing)

                # Assert
                self.assertNotIn("otal", comment)

    def test_without_a_baseline_says_so_and_lists_the_slowest_tests(self):
        # Arrange
        report = _report({f"a.test_{n:02}": float(n) for n in range(1, 31)}, ceiling=0)

        for existing in (False, True):
            with self.subTest(existing=existing):
                # Act
                comment = render_comment(report, None, existing=existing)

                # Assert
                self.assertTrue(comment.startswith(COMMENT_MARKER + "\n"))
                self.assertIn("No baseline from `main` was found", comment)
                self.assertIn("Slowest 25 of 30 tests in this run", comment)
                rows = _rows(comment)
                self.assertEqual(len(rows), 25)
                self.assertEqual(rows[0], ["`a.test_30`", "30.00 s"])

    def test_without_durations_posts_no_comment(self):
        # Act
        comments = [render_comment(None, None), render_comment(None, None, None, True)]

        # Assert
        self.assertEqual(comments, ["", ""])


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
        self.assertIn("**New tests over 1 s (1):**", output)
        self.assertIn("`main` at 0123456", output)

    def test_comment_prints_nothing_when_there_is_nothing_to_report(self):
        # Arrange
        report = json.dumps(_report({"a.test_a": 2.0}))
        path = self._write("durations.json", report)
        baseline = self._write("baseline.json", report)

        # Act
        output = self._run("comment", path, "--baseline", baseline)

        # Assert
        self.assertEqual(output, "")

    def test_comment_is_one_line_when_one_exists_and_there_is_nothing_to_report(self):
        # Arrange
        report = json.dumps(_report({"a.test_a": 2.0}))
        path = self._write("durations.json", report)
        baseline = self._write("baseline.json", report)

        # Act
        output = self._run("comment", path, "--baseline", baseline, "--existing")

        # Assert
        self.assertEqual(
            output, render_comment(json.loads(report), json.loads(report), None, True)
        )
        self.assertEqual(len(output.splitlines()), 2)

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
        comment = self._run("comment", path, "--existing")

        # Assert: the summary says so; the comment is left alone.
        self.assertIn("No test durations were recorded", summary)
        self.assertEqual(comment, "")
