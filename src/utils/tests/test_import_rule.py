import tomllib
from pathlib import Path
from unittest import TestCase

SRC = Path(__file__).resolve().parents[2]
SETTINGS_PACKAGES = {"config", "config_local"}


class ImportRuleTests(TestCase):
    def test_import_rule_covers_every_first_party_package(self):
        # Arrange
        packages = {init.parent.name for init in SRC.glob("*/__init__.py")}
        pyproject = tomllib.loads((SRC.parent / "pyproject.toml").read_text())

        # Act
        covered = set(pyproject["tool"]["importlinter"]["root_packages"])

        # Assert
        self.assertEqual(
            covered,
            packages - SETTINGS_PACKAGES,
            "Update root_packages under [tool.importlinter] in pyproject.toml.",
        )
