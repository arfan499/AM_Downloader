"""Default and persisted settings behaviour."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from amdownloader.app.settings import MAX_CONNS, Settings, default_settings, load_settings


class SettingsDefaultsTests(unittest.TestCase):
    def test_default_settings_use_64_connections_and_three_concurrent_downloads(self) -> None:
        settings = default_settings()

        self.assertEqual(settings.max_conns, 64)
        self.assertEqual(settings.max_concurrent, 3)
        self.assertEqual(MAX_CONNS, 999)

    def test_missing_connection_setting_defaults_to_64(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            config.write_text(json.dumps({"default_folder": directory}), encoding="utf-8")

            settings = load_settings(config)

        self.assertEqual(settings.max_conns, 64)
        self.assertEqual(settings.max_concurrent, 3)

    def test_explicit_saved_connection_setting_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            config.write_text(json.dumps({"default_folder": directory, "max_conns": 24}),
                              encoding="utf-8")

            settings = load_settings(config)

        self.assertEqual(settings.max_conns, 24)
        self.assertEqual(settings.max_concurrent, 3)

    def test_invalid_saved_connection_setting_defaults_to_64(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            config.write_text(json.dumps({"default_folder": directory, "max_conns": "invalid"}),
                              encoding="utf-8")

            settings = load_settings(config)

        self.assertEqual(settings.max_conns, 64)


if __name__ == "__main__":
    unittest.main()
