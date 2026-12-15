"""Render the per-test durations the test runner writes as Markdown for CI.

    python3 src/utils/test_durations.py summary DURATIONS
    python3 src/utils/test_durations.py comment DURATIONS [--baseline FILE]
        [--baseline-ref SHA] [--existing]

DURATIONS is the JSON file `utils.test_runner` writes when TEST_DURATIONS_FILE
is set: {"total": seconds, "ceiling": seconds, "tests": {test id: seconds}}.
`summary` is the job summary. `comment` is the pull request comment, compared
with the BASELINE file from `main` when there is one; it prints nothing when
there is nothing worth a comment (see `render_comment`).

Standard library only, so CI can run it with the system Python.
"""

import argparse
import json
import sys

# First line of the pull request comment; CI finds the comment to update by it.
COMMENT_MARKER = "<!-- test-durations -->"
SLOWEST_LIMIT = 25
# A new test is listed in the comment only when it takes longer than this.
NEW_TEST_SECONDS = 1.0
# A test counts as slower than the baseline only past both of these.
SLOWER_BY_SECONDS = 1.0
SLOWER_BY_FACTOR = 2.0


def load(path):
    """Read a durations file, or return None when it is missing or unreadable."""
    try:
        with open(path) as file:
            report = json.load(file)
    except OSError:
        return None
    except ValueError:
        return None
    if not isinstance(report, dict) or not isinstance(report.get("tests"), dict):
        return None
    return report


def slowest(tests, limit):
    return sorted(tests.items(), key=lambda item: (-item[1], item[0]))[:limit]


def table(header, rows):
    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join(["---"] + ["---:"] * (len(header) - 1)) + " |",
    ]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return lines


def seconds(value):
    return f"{value:.2f} s"


def slowest_table(report, limit=SLOWEST_LIMIT):
    return table(
        ["Test", "Time"],
        [
            [f"`{test_id}`", seconds(time)]
            for test_id, time in slowest(report["tests"], limit)
        ],
    )


def over_ceiling(report):
    """Tests over the report's ceiling, slowest first; none when it is off."""
    ceiling = report.get("ceiling") or 0
    if not ceiling:
        return []
    over = {t: time for t, time in report["tests"].items() if time > ceiling}
    return slowest(over, len(over))


def ceiling_line(report):
    """Lines saying how many tests are over the ceiling; none when none are."""
    count = len(over_ceiling(report))
    if not count:
        return []
    return [
        f"**{count} test(s) over the {report['ceiling']:g} s ceiling fail this run.**",
        "",
    ]


def render_summary(report, limit=SLOWEST_LIMIT):
    """The job summary: the slowest tests and the total."""
    if report is None:
        return "### Test durations\n\nNo test durations were recorded for this run.\n"
    tests = report["tests"]
    lines = [
        "### Test durations",
        "",
        f"{len(tests):,} tests, {seconds(report['total'])} in total "
        "(the sum of every test's own time, not the time on the clock).",
        "",
        *ceiling_line(report),
        f"Slowest {min(limit, len(tests))}:",
        "",
        *slowest_table(report, limit),
    ]
    return "\n".join(lines) + "\n"


def added_tests(report, baseline):
    """Tests in report that the baseline does not have, slowest first."""
    added = {
        test_id: time
        for test_id, time in report["tests"].items()
        if test_id not in baseline["tests"]
    }
    return slowest(added, len(added))


def slower_tests(report, baseline):
    """(test id, baseline seconds, seconds) for tests well past their baseline."""
    slower = []
    for test_id, time in report["tests"].items():
        before = baseline["tests"].get(test_id)
        if before is None:
            continue
        if time - before > SLOWER_BY_SECONDS and time > before * SLOWER_BY_FACTOR:
            slower.append((test_id, before, time))
    return sorted(slower, key=lambda item: (item[1] - item[2], item[0]))


def render_comment(report, baseline, baseline_ref=None, existing=False):
    """The pull request comment, or "" when there is nothing to post.

    With a baseline from main the comment is posted only when something needs
    attention: a new test over ``NEW_TEST_SECONDS``, a test well past its
    baseline (``slower_tests``) or a test over the ceiling. Otherwise nothing
    is posted, unless the pull request already has the comment (``existing``):
    then it becomes one line, so numbers from an earlier push do not stay up.

    Without a baseline there is nothing to compare with, so the comment lists
    the slowest tests instead. Without a report nothing is posted.
    """
    if report is None:
        return ""
    lines = [COMMENT_MARKER, "### Test durations", ""]
    too_slow = over_ceiling(report)
    if too_slow:
        lines += [
            f"**Over the {report['ceiling']:g} s ceiling ({len(too_slow):,}):** "
            "these fail the run",
            "",
            *table(
                ["Test", "Time"],
                [[f"`{test_id}`", seconds(time)] for test_id, time in too_slow],
            ),
            "",
        ]

    if baseline is None:
        lines += [
            "No baseline from `main` was found, so there is nothing to compare "
            f"with. Slowest {min(SLOWEST_LIMIT, len(report['tests']))} of "
            f"{len(report['tests']):,} tests in this run:",
            "",
            *slowest_table(report),
        ]
        return "\n".join(lines) + "\n"

    added = added_tests(report, baseline)
    slow_added = [(test_id, time) for test_id, time in added if time > NEW_TEST_SECONDS]
    slower = slower_tests(report, baseline)
    if not (too_slow or slow_added or slower):
        if not existing:
            return ""
        return (
            f"{COMMENT_MARKER}\n**Test durations:** the latest run has no new test "
            f"over {NEW_TEST_SECONDS:g} s and no test slower than on `main`.\n"
        )

    quick_added = len(added) - len(slow_added)
    if slow_added:
        lines += [
            f"**New tests over {NEW_TEST_SECONDS:g} s ({len(slow_added):,}):**",
            "",
            *table(
                ["Test", "Time"],
                [[f"`{test_id}`", seconds(time)] for test_id, time in slow_added],
            ),
        ]
        if quick_added:
            lines += ["", f"…and {quick_added:,} more under {NEW_TEST_SECONDS:g} s."]
    elif quick_added:
        lines.append(
            f"**New tests:** {quick_added:,}, none over {NEW_TEST_SECONDS:g} s"
        )
    else:
        lines.append("**New tests:** none")
    lines.append("")

    threshold = f"more than {SLOWER_BY_SECONDS:g} s and {SLOWER_BY_FACTOR:g}x slower"
    if slower:
        lines += [
            f"**Slower tests ({len(slower):,}):** {threshold} than on `main`",
            "",
            *table(
                ["Test", "`main`", "This run", "Change"],
                [
                    [
                        f"`{test_id}`",
                        seconds(before),
                        seconds(time),
                        f"{time / before:.1f}x" if before else "n/a",
                    ]
                    for test_id, before, time in slower
                ],
            ),
        ]
    else:
        lines.append(f"**Slower tests:** none ({threshold} than on `main`)")
    if baseline_ref:
        lines += ["", f"Compared with `main` at {baseline_ref[:7]}."]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    summary = commands.add_parser("summary", help="Markdown for the job summary")
    summary.add_argument("durations")
    comment = commands.add_parser("comment", help="Markdown for the PR comment")
    comment.add_argument("durations")
    comment.add_argument("--baseline", help="durations file from main")
    comment.add_argument("--baseline-ref", help="commit the baseline came from")
    comment.add_argument(
        "--existing",
        action="store_true",
        help="the pull request already has the comment",
    )
    args = parser.parse_args(argv)

    report = load(args.durations)
    if args.command == "summary":
        sys.stdout.write(render_summary(report))
    else:
        baseline = load(args.baseline) if args.baseline else None
        sys.stdout.write(
            render_comment(report, baseline, args.baseline_ref, args.existing)
        )


if __name__ == "__main__":
    main()
