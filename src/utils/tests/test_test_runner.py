import contextlib
import io
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.test import RequestFactory, override_settings
from rest_framework.throttling import AnonRateThrottle

from utils.test_runner import (
    DURATIONS_FILE_ENV,
    IsolatedCacheRunner,
    IsolatedParallelSuite,
    IsolatedRemoteRunner,
    collected_durations,
)


class CacheIsolationRunnerTests(unittest.TestCase):
    def _runners(self):
        yield unittest.TextTestRunner(
            stream=io.StringIO(),
            resultclass=IsolatedCacheRunner().get_resultclass(),
        )
        yield IsolatedRemoteRunner()

    def test_cache_and_throttles_work_within_tests_but_do_not_leak(self):
        # Arrange: both tests use the same IP and cache keys.
        class RequestTest(unittest.TestCase):
            def test_request(self):
                self.assertIsNone(cache.get("runner-isolation"))
                cache.set("runner-isolation", "present")
                self.assertEqual(cache.get("runner-isolation"), "present")
                request = RequestFactory().get("/api/leaderboard/reviewers/")
                request.user = SimpleNamespace(is_authenticated=False)
                for _ in range(50):
                    self.assertTrue(AnonRateThrottle().allow_request(request, None))
                self.assertFalse(AnonRateThrottle().allow_request(request, None))

        for runner in self._runners():
            with self.subTest(runner=type(runner).__name__):
                cache.set("runner-isolation", "left by an earlier test")

                # Act
                result = runner.run(
                    unittest.TestSuite(
                        [RequestTest("test_request"), RequestTest("test_request")]
                    )
                )

                # Assert
                if hasattr(result, "events"):
                    failures = [
                        event
                        for event in result.events
                        if event[0] in ("addError", "addFailure")
                    ]
                    self.assertEqual(failures, [])
                else:
                    self.assertTrue(result.wasSuccessful(), str(result))
                self.assertEqual(result.testsRun, 2)
                self.assertIsNone(cache.get("runner-isolation"))

    def test_cache_is_cleared_after_setup_failure(self):
        # Arrange
        class BrokenSetupTest(unittest.TestCase):
            def setUp(self):
                cache.set("runner-isolation", "left by failed setup")
                raise RuntimeError("setup failed")

            def test_request(self):
                pass

        for runner in self._runners():
            with self.subTest(runner=type(runner).__name__):
                # Act
                result = runner.run(
                    unittest.TestSuite([BrokenSetupTest("test_request")])
                )

                # Assert: remote results store errors as events.
                self.assertEqual(result.testsRun, 1)
                if hasattr(result, "events"):
                    self.assertTrue(
                        any(event[0] == "addError" for event in result.events)
                    )
                else:
                    self.assertEqual(len(result.errors), 1)
                self.assertIsNone(cache.get("runner-isolation"))


class QuickTest(unittest.TestCase):
    """Run by the tests below, never collected on its own (no ``test_`` name)."""

    def first(self):
        pass

    def second(self):
        pass


QUICK_IDS = [f"{__name__}.QuickTest.first", f"{__name__}.QuickTest.second"]


def _result(*durations):
    """A passing result that collected ``(test id, seconds)`` durations."""
    return SimpleNamespace(
        failures=[],
        errors=[],
        unexpectedSuccesses=[],
        collectedDurations=[
            (f"{test_id.rsplit('.', 1)[-1]} ({test_id})", seconds)
            for test_id, seconds in durations
        ],
    )


class DurationsTestCase(unittest.TestCase):
    def setUp(self):
        # The suite running these tests may itself be writing a durations
        # file; keep these runners away from it.
        environ = patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        os.environ.pop(DURATIONS_FILE_ENV, None)

    def _suite_result(self, result, ceiling=0, **runner_kwargs):
        """``(failure count, stderr)`` from the runner for ``result``."""
        stderr = io.StringIO()
        with (
            override_settings(TEST_DURATION_CEILING_SECONDS=ceiling),
            contextlib.redirect_stderr(stderr),
        ):
            failed = IsolatedCacheRunner(**runner_kwargs).suite_result(None, result)
        return failed, stderr.getvalue()


class CollectedDurationsTests(DurationsTestCase):
    def test_a_serial_run_collects_a_duration_for_every_test(self):
        # Arrange
        runner = unittest.TextTestRunner(
            stream=io.StringIO(),
            resultclass=IsolatedCacheRunner().get_resultclass(),
        )

        # Act
        result = runner.run(
            unittest.TestSuite([QuickTest("first"), QuickTest("second")])
        )

        # Assert
        self.assertEqual(sorted(collected_durations(result)), QUICK_IDS)

    def test_a_parallel_run_collects_the_durations_its_workers_report(self):
        # Arrange: a worker's result holds events; the parent replays them.
        tests = [QuickTest("first"), QuickTest("second")]
        worker_result = IsolatedRemoteRunner().run(unittest.TestSuite(tests))
        parent_result = IsolatedCacheRunner().get_resultclass()(
            io.StringIO(), descriptions=True, verbosity=0
        )

        # Act
        for event in worker_result.events:
            IsolatedParallelSuite([], 1).handle_event(parent_result, tests, event)

        # Assert
        durations = collected_durations(parent_result)
        self.assertEqual(sorted(durations), QUICK_IDS)
        self.assertTrue(all(seconds >= 0 for seconds in durations.values()))


class DurationsFileTests(DurationsTestCase):
    def test_durations_are_written_to_the_named_file(self):
        # Arrange
        result = _result(
            ("app.tests.Case.test_a", 1.5), ("app.tests.Case.test_b", 0.25)
        )
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "durations.json")
            os.environ[DURATIONS_FILE_ENV] = path

            # Act
            failed, _ = self._suite_result(result, ceiling=15)
            with open(path) as file:
                written = json.load(file)

        # Assert
        self.assertEqual(failed, 0)
        self.assertEqual(
            written,
            {
                "total": 1.75,
                "ceiling": 15,
                "tests": {"app.tests.Case.test_a": 1.5, "app.tests.Case.test_b": 0.25},
            },
        )

    def test_nothing_is_written_without_the_variable(self):
        # Arrange
        result = _result(("app.tests.Case.test_a", 1.5))

        # Act
        with patch("utils.test_runner.open", create=True) as opened:
            failed, stderr = self._suite_result(result)

        # Assert
        opened.assert_not_called()
        self.assertEqual((failed, stderr), (0, ""))

    def test_failures_are_still_counted(self):
        # Arrange
        result = _result(("app.tests.Case.test_a", 1.5))
        result.failures.append(("app.tests.Case.test_a", "traceback"))

        # Act
        failed, _ = self._suite_result(result)

        # Assert
        self.assertEqual(failed, 1)


class DurationCeilingTests(DurationsTestCase):
    def test_a_test_over_the_ceiling_fails_the_run_and_is_named(self):
        # Arrange
        result = _result(
            ("app.tests.Case.test_slow", 12.34),
            ("app.tests.Case.test_slower", 20.0),
            ("app.tests.Case.test_quick", 0.5),
        )

        # Act
        failed, stderr = self._suite_result(result, ceiling=10)

        # Assert: both offenders, slowest first, and not the quick test.
        self.assertEqual(failed, 2)
        self.assertIn("longer than the 10s ceiling", stderr)
        self.assertLess(
            stderr.index("20.0s  app.tests.Case.test_slower"),
            stderr.index("12.3s  app.tests.Case.test_slow\n"),
        )
        self.assertNotIn("test_quick", stderr)

    def test_tests_under_the_ceiling_pass(self):
        # Arrange
        result = _result(("app.tests.Case.test_a", 9.9), ("app.tests.Case.test_b", 10))

        # Act
        failed, stderr = self._suite_result(result, ceiling=10)

        # Assert
        self.assertEqual((failed, stderr), (0, ""))

    def test_zero_turns_the_ceiling_off(self):
        # Arrange
        result = _result(("app.tests.Case.test_slow", 500.0))

        # Act
        failed, stderr = self._suite_result(result, ceiling=0)

        # Assert
        self.assertEqual((failed, stderr), (0, ""))

    def test_time_at_a_debugger_prompt_is_not_held_against_a_test(self):
        # Arrange
        result = _result(("app.tests.Case.test_slow", 500.0))

        # Act
        failed, stderr = self._suite_result(result, ceiling=10, pdb=True)

        # Assert
        self.assertEqual((failed, stderr), (0, ""))
