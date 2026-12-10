"""hashutil: streaming file hash, digest normalisation, and verify_file semantics."""

from __future__ import annotations

import hashlib
import unittest

from amdownloader.util import hashutil
from tests.support import TemporaryDirTestCase

# The canonical, published SHA-256 of the ASCII bytes b"abc".  Pinned as a literal so the
# test asserts the *exact* hex, not just self-consistency.
ABC_SHA256 = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
# SHA-256 of the empty byte string.
EMPTY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


class Sha256FileTests(TemporaryDirTestCase):
    def _write(self, name: str, data: bytes):
        path = self.tmp / name
        path.write_bytes(data)
        return path

    def test_known_digest_exact_hex(self) -> None:
        path = self._write("abc.bin", b"abc")
        self.assertEqual(hashutil.sha256_file(path), ABC_SHA256)

    def test_matches_hashlib_for_arbitrary_bytes(self) -> None:
        data = bytes(range(256)) * 4096  # ~1 MiB, non-trivial
        path = self._write("blob.bin", data)
        self.assertEqual(
            hashutil.sha256_file(path), hashlib.sha256(data).hexdigest())

    def test_empty_file(self) -> None:
        path = self._write("empty.bin", b"")
        self.assertEqual(hashutil.sha256_file(path), EMPTY_SHA256)

    def test_chunking_matches_default(self) -> None:
        data = b"the quick brown fox jumps over the lazy dog" * 1000
        path = self._write("fox.bin", data)
        reference = hashutil.sha256_file(path)
        for chunk in (1, 2, 3, 7, 1024):
            with self.subTest(chunk=chunk):
                self.assertEqual(hashutil.sha256_file(path, chunk_size=chunk), reference)
        self.assertEqual(reference, hashlib.sha256(data).hexdigest())

    def test_non_positive_chunk_rejected(self) -> None:
        path = self._write("x.bin", b"data")
        with self.assertRaises(ValueError):
            hashutil.sha256_file(path, chunk_size=0)
        with self.assertRaises(ValueError):
            hashutil.sha256_file(path, chunk_size=-1)

    def test_missing_file_raises_oserror(self) -> None:
        with self.assertRaises(OSError):
            hashutil.sha256_file(self.tmp / "nope.bin")


class NormaliseDigestTests(unittest.TestCase):
    def test_bare_lower_and_upper(self) -> None:
        self.assertEqual(hashutil.normalise_digest(ABC_SHA256), ABC_SHA256)
        self.assertEqual(hashutil.normalise_digest(ABC_SHA256.upper()), ABC_SHA256)

    def test_sha256_colon_prefix(self) -> None:
        self.assertEqual(hashutil.normalise_digest("SHA256:" + ABC_SHA256), ABC_SHA256)
        self.assertEqual(hashutil.normalise_digest("sha256: " + ABC_SHA256), ABC_SHA256)

    def test_sha256_equals_prefix(self) -> None:
        self.assertEqual(hashutil.normalise_digest("SHA256=" + ABC_SHA256), ABC_SHA256)
        self.assertEqual(hashutil.normalise_digest("  sha256 =" + ABC_SHA256 + "  "), ABC_SHA256)

    def test_sha256sum_line_with_filename(self) -> None:
        # text mode (two spaces) and binary mode (asterisk)
        self.assertEqual(
            hashutil.normalise_digest(f"{ABC_SHA256}  AMDownloader-setup.exe"), ABC_SHA256)
        self.assertEqual(
            hashutil.normalise_digest(f"{ABC_SHA256.upper()} *file.bin"), ABC_SHA256)
        self.assertEqual(
            hashutil.normalise_digest(f"sha256: {ABC_SHA256}  /tmp/x"), ABC_SHA256)

    def test_surrounding_whitespace(self) -> None:
        self.assertEqual(hashutil.normalise_digest("\n\t " + ABC_SHA256 + " \n"), ABC_SHA256)

    def test_rejects_wrong_length(self) -> None:
        with self.assertRaises(ValueError):
            hashutil.normalise_digest(ABC_SHA256[:63])  # 63 chars
        with self.assertRaises(ValueError):
            hashutil.normalise_digest(ABC_SHA256 + "ab")  # 66 chars

    def test_rejects_non_hex(self) -> None:
        bad = "z" + ABC_SHA256[1:]
        self.assertEqual(len(bad), 64)
        with self.assertRaises(ValueError):
            hashutil.normalise_digest(bad)

    def test_rejects_empty_and_tag_only(self) -> None:
        with self.assertRaises(ValueError):
            hashutil.normalise_digest("")
        with self.assertRaises(ValueError):
            hashutil.normalise_digest("   ")
        with self.assertRaises(ValueError):
            hashutil.normalise_digest("sha256:")

    def test_rejects_non_string(self) -> None:
        with self.assertRaises(ValueError):
            hashutil.normalise_digest(None)  # type: ignore[arg-type]


class VerifyFileTests(TemporaryDirTestCase):
    def test_true_on_match(self) -> None:
        path = self.tmp / "abc.bin"
        path.write_bytes(b"abc")
        ok, actual = hashutil.verify_file(path, "SHA256:" + ABC_SHA256.upper())
        self.assertTrue(ok)
        self.assertEqual(actual, ABC_SHA256)

    def test_false_on_mismatch(self) -> None:
        path = self.tmp / "abc.bin"
        path.write_bytes(b"abcd")  # changed byte
        ok, actual = hashutil.verify_file(path, ABC_SHA256)
        self.assertFalse(ok)
        self.assertEqual(actual, hashlib.sha256(b"abcd").hexdigest())

    def test_malformed_expectation_raises_before_touching_file(self) -> None:
        # No file is created: normalise_digest must raise ValueError first.
        with self.assertRaises(ValueError):
            hashutil.verify_file(self.tmp / "does-not-exist.bin", "not-a-digest")

    def test_missing_file_raises_oserror(self) -> None:
        with self.assertRaises(OSError):
            hashutil.verify_file(self.tmp / "missing.bin", ABC_SHA256)


if __name__ == "__main__":
    unittest.main()
