from unittest.mock import patch

from django.test import TestCase, override_settings

from research_ai.models import ProspectRun
from research_ai.services.prospect_signals.run_service import ProspectRunService
from research_ai.tasks import run_prospect_signals_task


class ProspectSignalsTaskTests(TestCase):
    @override_settings(PRODUCTION=False, X_BEARER_TOKEN="test-token")
    def test_a_scheduled_run_does_nothing_outside_production(self):
        # Act
        result = run_prospect_signals_task(include_grok=True)

        # Assert
        self.assertEqual(result, {"status": None})
        self.assertFalse(ProspectRun.objects.exists())

    @override_settings(PRODUCTION=True, X_BEARER_TOKEN="")
    def test_a_scheduled_run_does_nothing_without_an_x_token(self):
        # Act
        result = run_prospect_signals_task()

        # Assert
        self.assertEqual(result, {"status": None})
        self.assertFalse(ProspectRun.objects.exists())

    @override_settings(PRODUCTION=True, X_BEARER_TOKEN="test-token")
    def test_a_scheduled_run_starts_and_runs_in_production(self):
        # Arrange
        with patch.object(ProspectRunService, "run", return_value="done") as run:
            # Act
            result = run_prospect_signals_task(include_grok=True)

        # Assert
        created = ProspectRun.objects.get()
        self.assertEqual(result, {"status": "done"})
        self.assertEqual((created.trigger, created.include_grok), ("schedule", True))
        run.assert_called_once_with(created.id)

    @override_settings(PRODUCTION=True, X_BEARER_TOKEN="test-token")
    def test_a_scheduled_run_does_nothing_while_one_is_running(self):
        # Arrange
        running, _ = ProspectRunService().start(trigger="manual", include_grok=False)

        with patch.object(ProspectRunService, "run") as run:
            # Act
            result = run_prospect_signals_task()

        # Assert
        self.assertEqual(result, {"status": None})
        run.assert_not_called()
        self.assertEqual(ProspectRun.objects.get().id, running.id)

    def test_a_manual_run_is_run_by_id(self):
        # Arrange
        with patch.object(ProspectRunService, "run", return_value="done") as run:
            # Act
            result = run_prospect_signals_task(trigger="manual", run_id=7)

        # Assert
        self.assertEqual(result, {"run_id": 7, "status": "done"})
        run.assert_called_once_with(7)
