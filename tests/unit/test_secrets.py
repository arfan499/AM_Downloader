"""DPAPI proxy for settings secrets: round-trip, pass-through, degradation, no leaks.

Run on this Windows machine every case is exercised against the real crypt32; the
degrade cases simulate a host without DPAPI by forcing the module's cached API state to
``None`` (never by monkey-patching the calls themselves).
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from amdownloader.util import secrets


class ProtectRoundTripTests(unittest.TestCase):
    def test_round_trip_on_this_machine(self) -> None:
        self.assertTrue(secrets.available(), "DPAPI must be usable on this Windows host")
        value = "sup3r-s3cr3t \u00e9\u00fc"  # non-ascii to pin the utf-8 encoding
        wrapped = secrets.protect(value)
        self.assertTrue(wrapped.startswith("dpapi:"), wrapped[:16])
        self.assertTrue(secrets.is_protected(wrapped))
        self.assertEqual(secrets.unprotect(wrapped), value)

    def test_empty_stays_empty(self) -> None:
        self.assertEqual(secrets.protect(""), "")
        self.assertEqual(secrets.unprotect(""), "")
        self.assertFalse(secrets.is_protected(""))

    def test_plaintext_passes_through_unprotect(self) -> None:
        # A config written before the dpapi era must load unchanged.
        for value in ("hunter2", "http://user:pass@proxy:8080", "anything at all"):
            self.assertEqual(secrets.unprotect(value), value)

    def test_protected_output_is_not_the_plaintext(self) -> None:
        value = "correct horse battery staple"
        wrapped = secrets.protect(value)
        self.assertNotEqual(wrapped, value)
        self.assertNotIn(value, wrapped)
        self.assertNotIn(value.encode("utf-8"), wrapped.encode("ascii"))

    def test_second_protect_differs_so_compare_by_decrypting(self) -> None:
        # DPAPI salts each blob, so ciphertext equality is not a valid comparison.
        value = "same-input"
        first = secrets.protect(value)
        second = secrets.protect(value)
        self.assertNotEqual(first, second)
        self.assertEqual(secrets.unprotect(first), secrets.unprotect(second))

    def test_corrupted_dpapi_blob_returns_empty_not_raise(self) -> None:
        good = secrets.protect("payload")
        body = good[len("dpapi:"):]
        corrupted = "dpapi:" + ("A" if body[0] != "A" else "B") + body[1:]
        self.assertEqual(secrets.unprotect(corrupted), "")
        # base64-undecodable tail too
        self.assertEqual(secrets.unprotect("dpapi:!!!not-base64!!!"), "")
        # valid base64, not a DPAPI blob
        self.assertEqual(secrets.unprotect("dpapi:aGVsbG8gd29ybGQ="), "")


class DegradationTests(unittest.TestCase):
    """Everything must behave when DPAPI is absent (non-Windows or crypt32 missing)."""

    def test_protect_passes_through_when_unavailable(self) -> None:
        with patch.object(secrets, "_api_state", None):
            self.assertFalse(secrets.available())
            self.assertEqual(secrets.protect("s3cret"), "s3cret")

    def test_dpapi_value_returns_empty_when_unavailable(self) -> None:
        real = secrets.protect("s3cret")
        self.assertTrue(secrets.is_protected(real))
        with patch.object(secrets, "_api_state", None):
            self.assertEqual(secrets.unprotect(real), "")

    def test_is_protected_does_not_need_the_api(self) -> None:
        with patch.object(secrets, "_api_state", None):
            self.assertTrue(secrets.is_protected("dpapi:whatever"))
            self.assertFalse(secrets.is_protected("plaintext"))

    def test_empty_input_short_circuits_even_without_dpapi(self) -> None:
        with patch.object(secrets, "_api_state", None):
            self.assertEqual(secrets.protect(""), "")


class RobustnessTests(unittest.TestCase):
    def test_non_string_input_does_not_raise(self) -> None:
        self.assertEqual(secrets.protect(""), secrets.protect(None))  # type: ignore[arg-type]
        self.assertEqual(secrets.unprotect(None), "")  # type: ignore[arg-type]

    def test_bare_prefix_returns_empty(self) -> None:
        self.assertEqual(secrets.unprotect("dpapi:"), "")

    def test_cross_entropy_cannot_decrypt(self) -> None:
        # A blob protected with different entropy (simulating another app) must not round
        # trip through us; the contract says "" on undecryptable, never raise.
        good = secrets.protect("s3cret")
        with patch.object(secrets, "_ENTROPY", b"AMDownloader:something-else:v9"):
            self.assertEqual(secrets.unprotect(good), "")
        # And our module still works afterwards.
        self.assertEqual(secrets.unprotect(good), "s3cret")


if __name__ == "__main__":
    unittest.main()
