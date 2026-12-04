"""Theme selection: light, dark, and "auto" (follow the Windows app theme)."""

from __future__ import annotations

import unittest

from amdownloader.app.settings import Settings
from amdownloader.ui.theme import PALETTES, detect_system_mode, resolve_mode, tag_colors


class ResolveModeTests(unittest.TestCase):
    def test_explicit_modes_pass_through(self) -> None:
        self.assertEqual(resolve_mode("light"), "light")
        self.assertEqual(resolve_mode("dark"), "dark")

    def test_auto_resolves_to_a_real_palette(self) -> None:
        self.assertIn(resolve_mode("auto"), PALETTES)

    def test_auto_matches_system_detection(self) -> None:
        self.assertEqual(resolve_mode("auto"), detect_system_mode())

    def test_unknown_and_empty_values_fall_back_to_light(self) -> None:
        for value in ("", "nonsense", None, "  "):
            self.assertEqual(resolve_mode(value), "light", value)

    def test_case_and_whitespace_are_tolerated(self) -> None:
        self.assertEqual(resolve_mode(" DARK "), "dark")
        self.assertIn(resolve_mode(" AUTO "), PALETTES)


class SettingsThemeTests(unittest.TestCase):
    def test_auto_survives_normalisation(self) -> None:
        settings = Settings(default_folder="C:/tmp", theme="auto").normalized()
        self.assertEqual(settings.theme, "auto")

    def test_bogus_theme_is_normalised_to_light(self) -> None:
        settings = Settings(default_folder="C:/tmp", theme="chartreuse").normalized()
        self.assertEqual(settings.theme, "light")

    def test_tag_colors_resolves_auto(self) -> None:
        """Regression: 'auto' fell through to the light palette, painting dark-on-dark rows."""
        self.assertEqual(tag_colors("auto"), tag_colors(detect_system_mode()))

    def test_dark_palette_rows_differ_from_the_background(self) -> None:
        dark = PALETTES["dark"]
        for state, colour in tag_colors("dark").items():
            self.assertNotEqual(colour.lower(), dark["bg"].lower(), f"{state} invisible")

    def test_palettes_have_the_keys_the_ui_uses(self) -> None:
        required = {"bg", "fg", "field", "accent", "select_bg", "select_fg", "border",
                    "status_bg", "state_active", "state_complete", "state_paused",
                    "state_failed", "state_canceled", "state_queued"}
        for name, palette in PALETTES.items():
            self.assertEqual(required - set(palette), set(), f"{name} is missing keys")


if __name__ == "__main__":
    unittest.main()
