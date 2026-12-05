"""Test runner: isolates the in-memory cache between tests, including parallel
workers, records how long each test took and fails the run on a test that is
far too slow."""

import json
import os
import sys
import unittest

from django.conf import settings
from django.core.cache import cache
from django.test.runner import (
    DiscoverRunner,
    ParallelTestSuite,
    RemoteTestResult,
    RemoteTestRunner,
)

# Names a file to write per-test durations to, as JSON. Unset writes nothing.
DURATIONS_FILE_ENV = "TEST_DURATIONS_FILE"


def collected_durations(result):
    """Map test id to seconds from the durations unittest collected on result.

    Parallel workers send theirs back as events that Django replays into the
    parent result, so this covers every test either way.
    """
    durations = {}
    for description, seconds in getattr(result, "collectedDurations", ()):
        # str(test) is "test_method (package.module.Class.test_method)".
        name, _, test_id = description.partition(" (")
        durations[test_id[:-1] if test_id.endswith(")") else name] = seconds
    return durations


class CacheIsolationMixin:
    def startTest(self, test):  # noqa: N802 - unittest hook
        cache.clear()
        super().startTest(test)

    def stopTest(self, test):  # noqa: N802 - unittest hook
        try:
            super().stopTest(test)
        finally:
            cache.clear()


class IsolatedRemoteResult(CacheIsolationMixin, RemoteTestResult):
    pass


class IsolatedRemoteRunner(RemoteTestRunner):
    resultclass = IsolatedRemoteResult


class IsolatedParallelSuite(ParallelTestSuite):
    runner_class = IsolatedRemoteRunner


class IsolatedCacheRunner(DiscoverRunner):
    parallel_test_suite = IsolatedParallelSuite

    def get_resultclass(self):
        base = super().get_resultclass() or unittest.TextTestResult

        class IsolatedResult(CacheIsolationMixin, base):
            pass

        return IsolatedResult

    def suite_result(self, suite, result, **kwargs):
        failed = super().suite_result(suite, result, **kwargs)
        durations = collected_durations(result)
        ceiling = self.duration_ceiling()

        path = os.environ.get(DURATIONS_FILE_ENV)
        if path:
            report = {
                "total": sum(durations.values()),
                "ceiling": ceiling,
                "tests": durations,
            }
            with open(path, "w") as file:
                json.dump(report, file, indent=1, sort_keys=True)

        too_slow = {
            test_id: seconds
            for test_id, seconds in durations.items()
            if ceiling and seconds > ceiling
        }
        if too_slow:
            lines = [
                f"\nFAILED: {len(too_slow)} test(s) took longer than the "
                f"{ceiling:g}s ceiling (TEST_DURATION_CEILING_SECONDS):"
            ]
            lines += [
                f"  {seconds:.1f}s  {test_id}"
                for test_id, seconds in sorted(
                    too_slow.items(), key=lambda item: -item[1]
                )
            ]
            sys.stderr.write("\n".join(lines) + "\n")
        return failed + len(too_slow)

    def duration_ceiling(self):
        """Seconds a single test may take; 0 turns the check off."""
        if self.pdb:
            # Time spent at a debugger prompt is not the test being slow.
            return 0
        return getattr(settings, "TEST_DURATION_CEILING_SECONDS", 0)
