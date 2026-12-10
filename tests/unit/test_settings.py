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

    # -- v0.6.1: speed limit, finish notifications, queue-finish action -------

    def test_new_settings_defaults(self) -> None:
        from amdownloader.app.settings import MAX_SPEED_KBPS, QUEUE_ACTIONS
        settings = default_settings()
        self.assertEqual(settings.max_speed_kbps, 0)
        self.assertTrue(settings.notify_on_finish)
        self.assertEqual(settings.on_queue_finish, "nothing")
        self.assertEqual(QUEUE_ACTIONS, ("nothing", "sleep", "shutdown", "quit"))
        self.assertEqual(MAX_SPEED_KBPS, 1_000_000)

    def test_max_speed_kbps_clamps_low_and_high(self) -> None:
        from amdownloader.app.settings import MAX_SPEED_KBPS
        self.assertEqual(Settings(default_folder="x", max_speed_kbps=-5).normalized().max_speed_kbps, 0)
        self.assertEqual(Settings(default_folder="x", max_speed_kbps=0).normalized().max_speed_kbps, 0)
        self.assertEqual(Settings(default_folder="x", max_speed_kbps=300).normalized().max_speed_kbps, 300)
        self.assertEqual(
            Settings(default_folder="x", max_speed_kbps=99_999_999).normalized().max_speed_kbps,
            MAX_SPEED_KBPS)

    def test_max_speed_kbps_non_numeric_falls_back_to_unlimited(self) -> None:
        self.assertEqual(Settings(default_folder="x", max_speed_kbps="fast").normalized().max_speed_kbps, 0)

    def test_unknown_queue_action_normalises_to_nothing(self) -> None:
        for value in ("", "reboot", "HIBERNATE", None, 7):
            settings = Settings(default_folder="x", on_queue_finish=value).normalized()
            self.assertEqual(settings.on_queue_finish, "nothing", repr(value))

    def test_every_queue_action_survives_normalisation(self) -> None:
        from amdownloader.app.settings import QUEUE_ACTIONS
        for value in QUEUE_ACTIONS:
            settings = Settings(default_folder="x", on_queue_finish=value).normalized()
            self.assertEqual(settings.on_queue_finish, value, value)

    def test_notify_on_finish_normalises_to_bool(self) -> None:
        self.assertIs(Settings(default_folder="x", notify_on_finish=1).normalized().notify_on_finish,
                      True)
        self.assertIs(Settings(default_folder="x", notify_on_finish=0).normalized().notify_on_finish,
                      False)

    def test_legacy_config_without_the_three_new_keys_loads(self) -> None:
        # A config written before 0.6.1 has none of these keys: it must load with the defaults.
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            config.write_text(json.dumps({"default_folder": directory, "max_conns": 12}),
                              encoding="utf-8")
            settings = load_settings(config)
        self.assertEqual(settings.max_conns, 12)
        self.assertEqual(settings.max_speed_kbps, 0)
        self.assertTrue(settings.notify_on_finish)
        self.assertEqual(settings.on_queue_finish, "nothing")

    def test_new_settings_survive_save_load_round_trip(self) -> None:
        from amdownloader.app.settings import save_settings
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            save_settings(Settings(default_folder=directory, max_speed_kbps=250,
                                   notify_on_finish=False, on_queue_finish="shutdown"), config)
            settings = load_settings(config)
        self.assertEqual(settings.max_speed_kbps, 250)
        self.assertIs(settings.notify_on_finish, False)
        self.assertEqual(settings.on_queue_finish, "shutdown")

    # -- v0.6.1: host profiles, cookies at rest, auto-organise ----------------

    def test_host_profiles_default_empty_and_organise_default_off(self) -> None:
        settings = default_settings()
        self.assertEqual(settings.host_profiles, {})
        self.assertIs(settings.auto_organise, False)

    def test_host_profiles_normalisation(self) -> None:
        from amdownloader.app.settings import MAX_HOST_PROFILES
        raw = {
            " CDN.Example.COM ": {"referer": " https://ref ", "user_agent": "UA",
                                  "cookies": "a=1", "bogus": "x"},
            "port.host:8080": {"referer": "nope"},
            "bad host": {"referer": "nope"},
            "has/path": {"referer": "nope"},
            "": {"referer": "nope"},
            "keep.com": {"cookies": ""},          # every value blank -> host dropped
            "num.com": {"user_agent": 5},         # non-str value pair dropped
            "dup.com": {"referer": "first"},
            "DUP.COM": {"referer": "second"},     # case collision: first wins
        }
        settings = Settings(default_folder="x", host_profiles=raw).normalized()
        self.assertEqual(settings.host_profiles,
                         {"cdn.example.com": {"referer": "https://ref", "user_agent": "UA",
                                              "cookies": "a=1"},
                          "dup.com": {"referer": "first"}})
        # A non-dict profiles blob normalises to empty instead of raising.
        self.assertEqual(Settings(default_folder="x", host_profiles="junk")
                         .normalized().host_profiles, {})
        # The cap: 250 hosts collapse to MAX_HOST_PROFILES.
        many = {f"h{i}.com": {"referer": "r"} for i in range(250)}
        self.assertEqual(len(Settings(default_folder="x", host_profiles=many)
                             .normalized().host_profiles), MAX_HOST_PROFILES)

    def test_host_profile_for_exact_suffix_longest_and_none(self) -> None:
        from amdownloader.app.settings import host_profile_for
        profiles = {"example.com": {"referer": "root"},
                    "cdn.example.com": {"user_agent": "y"},
                    "co.uk": {"referer": "tld"}}
        self.assertEqual(host_profile_for(profiles, "cdn.example.com"), {"user_agent": "y"})
        self.assertEqual(host_profile_for(profiles, "a.cdn.example.com"), {"user_agent": "y"})
        self.assertEqual(host_profile_for(profiles, "www.example.com"), {"referer": "root"})
        self.assertEqual(host_profile_for(profiles, "sub.example.co.uk"), {"referer": "tld"})
        self.assertEqual(host_profile_for(profiles, "other.org"), {})
        self.assertEqual(host_profile_for(profiles, "EXAMPLE.COM "), {"referer": "root"})
        self.assertEqual(host_profile_for({}, "example.com"), {})
        self.assertEqual(host_profile_for(None, "example.com"), {})
        self.assertEqual(host_profile_for(profiles, ""), {})
        # The result is a copy: editing it must never mutate the settings map.
        got = host_profile_for(profiles, "example.com")
        got["referer"] = "tampered"
        self.assertEqual(profiles["example.com"], {"referer": "root"})

    def test_cookie_profile_is_protected_on_disk_and_plain_in_memory(self) -> None:
        from amdownloader.app.settings import save_settings
        secret = "session=S3KRET-TOKEN; theme=dark"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            save_settings(Settings(default_folder=directory,
                                   host_profiles={"a.com": {"cookies": secret,
                                                             "referer": "https://ref"}}),
                          config)
            raw_text = config.read_text(encoding="utf-8")
            self.assertNotIn("S3KRET-TOKEN", raw_text)  # never plaintext on disk
            settings = load_settings(config)
        self.assertEqual(settings.host_profiles["a.com"]["cookies"], secret)
        self.assertEqual(settings.host_profiles["a.com"]["referer"], "https://ref")

    def test_auto_organise_survives_save_load_round_trip(self) -> None:
        from amdownloader.app.settings import save_settings
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            save_settings(Settings(default_folder=directory, auto_organise=True), config)
            self.assertIs(load_settings(config).auto_organise, True)
            self.assertIs(load_settings(Path(directory) / "absent.json").auto_organise, False)

    def test_window_geometry_defaults_to_empty(self) -> None:
        self.assertEqual(default_settings().window_geometry, "")

    def test_window_geometry_survives_save_load_round_trip(self) -> None:
        from amdownloader.app.settings import save_settings
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            save_settings(Settings(default_folder=directory,
                                   window_geometry="1280x800+40+20"), config)
            self.assertEqual(load_settings(config).window_geometry, "1280x800+40+20")
            self.assertEqual(load_settings(Path(directory) / "absent.json").window_geometry, "")

    def test_window_geometry_allows_negative_position(self) -> None:
        from amdownloader.app.settings import save_settings
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            save_settings(Settings(default_folder=directory, window_geometry="1024x640-30-15"),
                          config)
            self.assertEqual(load_settings(config).window_geometry, "1024x640-30-15")

    def test_window_geometry_normalises_malformed_to_empty(self) -> None:
        from amdownloader.app.settings import save_settings
        for junk in ("", "wide", "9999999x800", "800x600+xx", "1024x640++30",
                     "not a geometry", "1024", "1024x640extra", "1024;640"):
            self.assertEqual(Settings(default_folder="x", window_geometry=junk)
                             .normalized().window_geometry, "",
                             f"a hand-edited {junk!r} must normalise to empty")

    def test_malformed_window_geometry_on_disk_falls_back_to_empty(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            config.write_text(json.dumps({"default_folder": directory,
                                          "window_geometry": "hide the window"}),
                              encoding="utf-8")
            self.assertEqual(load_settings(config).window_geometry, "")

    def test_non_string_window_geometry_is_rejected(self) -> None:
        # A hand-edited config with a list/int must not crash normalisation or reach Tk.
        for value in (123, ["1024", "640"], None):
            self.assertEqual(Settings(default_folder="x", window_geometry=value)
                             .normalized().window_geometry, "")


if __name__ == "__main__":
    unittest.main()
