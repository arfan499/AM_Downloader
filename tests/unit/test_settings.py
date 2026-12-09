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
        # New contract: the stored spec is canonical (no password); an inline password moves
        # to proxy_password. Same information, safer representation.
        settings = Settings(default_folder="x", proxy="http://user:pass@host:7897").normalized()
        self.assertEqual(settings.proxy, "http://user@host:7897")
        self.assertEqual(settings.proxy_password, "pass")

    def test_proxy_password_separate_field_is_kept(self) -> None:
        # A canonical spec (username but no inline password) keeps the separate field, so a
        # save/load round trip cannot wipe the stored password.
        settings = Settings(default_folder="x", proxy="socks5://u@host:1080",
                            proxy_password="pw").normalized()
        self.assertEqual(settings.proxy, "socks5://u@host:1080")
        self.assertEqual(settings.proxy_password, "pw")

    def test_inline_password_wins_over_the_separate_field(self) -> None:
        settings = Settings(default_folder="x", proxy="socks5://u:inline@host:1080",
                            proxy_password="other").normalized()
        self.assertEqual(settings.proxy, "socks5://u@host:1080")
        self.assertEqual(settings.proxy_password, "inline")

    def test_auto_and_direct_never_carry_a_password(self) -> None:
        for value in ("", "auto", "direct", "none"):
            settings = Settings(default_folder="x", proxy=value,
                                proxy_password="secret").normalized()
            self.assertEqual(settings.proxy_password, "", value)

    def test_malformed_proxy_is_kept_as_typed_without_raising(self) -> None:
        settings = Settings(default_folder="x", proxy="ftp://bad host",
                            proxy_password="keep").normalized()
        self.assertEqual(settings.proxy, "ftp://bad host")
        self.assertEqual(settings.proxy_password, "keep")

    def test_proxy_password_is_protected_on_disk_and_plaintext_in_memory(self) -> None:
        from amdownloader.app.settings import save_settings
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            save_settings(Settings(default_folder=directory, proxy="socks5://u@host:1080",
                                   proxy_password="s3cr3t-pw"), config)
            raw = config.read_text(encoding="utf-8")
            settings = load_settings(config)
        self.assertIn('"proxy_password": "dpapi:', raw)
        self.assertNotIn("s3cr3t-pw", raw)
        self.assertEqual(settings.proxy, "socks5://u@host:1080")
        self.assertEqual(settings.proxy_password, "s3cr3t-pw")

    def test_legacy_config_without_password_key_loads(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            config.write_text(json.dumps({"default_folder": directory,
                                          "proxy": "http://127.0.0.1:7897"}), encoding="utf-8")
            settings = load_settings(config)
        self.assertEqual(settings.proxy, "http://127.0.0.1:7897")
        self.assertEqual(settings.proxy_password, "")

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
