"""Default and persisted settings behaviour."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from amdownloader.app.settings import (
    AUTO_UPDATE_MODES,
    MAX_CONNS,
    Settings,
    default_settings,
    load_settings,
)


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

    def test_proxy_defaults_to_auto(self) -> None:
        self.assertEqual(default_settings().proxy, "")

    def test_proxy_persisted_and_canonical(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            config.write_text(json.dumps({"default_folder": directory, "proxy": " DIRECT "}),
                              encoding="utf-8")
            settings = load_settings(config)
        self.assertEqual(settings.proxy, "direct")

    def test_proxy_keeps_an_explicit_url(self) -> None:
        settings = Settings(default_folder="x", proxy="http://user:pass@host:7897").normalized()
        self.assertEqual(settings.proxy, "http://user:pass@host:7897")

    def test_proxy_survives_save_load_round_trip(self) -> None:
        from amdownloader.app.settings import save_settings
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            save_settings(Settings(default_folder=directory, proxy="http://127.0.0.1:7897"), config)
            settings = load_settings(config)
        self.assertEqual(settings.proxy, "http://127.0.0.1:7897")

    def test_auto_update_defaults_to_ask(self) -> None:
        self.assertEqual(default_settings().auto_update, "ask")
        self.assertEqual(AUTO_UPDATE_MODES, ("ask", "auto"))

    def test_auto_update_normalisation_accepts_the_two_modes(self) -> None:
        for value in ("ask", "auto"):
            settings = Settings(default_folder="x", auto_update=value).normalized()
            self.assertEqual(settings.auto_update, value, value)

    def test_auto_update_normalisation_maps_junk_to_ask(self) -> None:
        # A hand-edited config must never silently enable an automatic restart.
        for value in ("", "ALWAYS", "yes", None, 5):
            settings = Settings(default_folder="x", auto_update=value).normalized()
            self.assertEqual(settings.auto_update, "ask", repr(value))

    def test_invalid_saved_auto_update_falls_back_to_ask(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            config.write_text(json.dumps({"default_folder": directory, "auto_update": "ALWAYS"}),
                              encoding="utf-8")
            settings = load_settings(config)
        self.assertEqual(settings.auto_update, "ask")

    def test_auto_update_survives_save_load_round_trip(self) -> None:
        from amdownloader.app.settings import save_settings
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            save_settings(Settings(default_folder=directory, auto_update="auto"), config)
            settings = load_settings(config)
        self.assertEqual(settings.auto_update, "auto")


if __name__ == "__main__":
    unittest.main()
