"""Part-file preallocation, positioned writes and atomic commit."""

from __future__ import annotations

import os
import unittest

from amdownloader.fs.partfile import PartFile, PartFileError, SegmentWriter
from amdownloader.fs.prealloc import (
    InsufficientSpaceError,
    ensure_preallocated,
    preallocate,
)
from tests.support import TemporaryDirTestCase


class PreallocTests(TemporaryDirTestCase):
    def test_preallocate_and_extend_and_trim(self) -> None:
        path = self.tmp / "a.bin"
        preallocate(path, 10)
        self.assertEqual(path.stat().st_size, 10)
        ensure_preallocated(path, 20)
        self.assertEqual(path.stat().st_size, 20)
        ensure_preallocated(path, 5)
        self.assertEqual(path.stat().st_size, 5)

    def test_invalid_size(self) -> None:
        with self.assertRaises(ValueError):
            preallocate(self.tmp / "a.bin", -1)
        with self.assertRaises(ValueError):
            ensure_preallocated(self.tmp / "a.bin", -1)

    def test_insufficient_space_is_reported(self) -> None:
        from amdownloader.fs.prealloc import require_space
        with self.assertRaises(InsufficientSpaceError):
            require_space(self.tmp, 10 ** 18)


class SegmentWriterTests(TemporaryDirTestCase):
    def test_contiguous_writes_and_readback(self) -> None:
        part = PartFile(self.tmp / "part.bin", 8)
        writer = part.writer(0)
        writer.write(0, b"abcd")
        writer.write(4, b"efgh")
        writer.close()
        self.assertEqual((self.tmp / "part.bin").read_bytes(), b"abcdefgh")

    def test_gap_is_refused(self) -> None:
        part = PartFile(self.tmp / "part.bin", 8)
        writer = part.writer(0)
        writer.write(0, b"abcd")
        with self.assertRaises(PartFileError):
            writer.write(6, b"xx")
        writer.close()

    def test_reposition_flushes_and_restarts_run(self) -> None:
        part = PartFile(self.tmp / "part.bin", 8)
        writer = part.writer(0)
        writer.write(0, b"abcd")
        writer.reposition(4)
        writer.write(4, b"WXYZ")
        writer.close()
        self.assertEqual((self.tmp / "part.bin").read_bytes(), b"abcdWXYZ")

    def test_closed_writer_refuses_work(self) -> None:
        part = PartFile(self.tmp / "part.bin", 4)
        writer = part.writer(0)
        writer.close()
        with self.assertRaises(PartFileError):
            writer.write(0, b"x")
        with self.assertRaises(PartFileError):
            writer.reposition(0)

    def test_rejects_negative_offset(self) -> None:
        part = PartFile(self.tmp / "part.bin", 4)
        writer = part.writer(0)
        with self.assertRaises(ValueError):
            writer.write(-1, b"x")
        writer.close()


class PartFileTests(TemporaryDirTestCase):
    def test_commit_moves_file_atomically(self) -> None:
        path = self.tmp / "part.bin"
        final = self.tmp / "final.bin"
        part = PartFile(path, 4)
        writer = part.writer(0)
        writer.write(0, b"data")
        result = part.commit(final, expected_size=4)
        self.assertEqual(result, final)
        self.assertEqual(final.read_bytes(), b"data")
        self.assertFalse(path.exists())

    def test_commit_size_mismatch_is_an_error(self) -> None:
        part = PartFile(self.tmp / "part.bin", 4)
        with self.assertRaises(PartFileError):
            part.commit(self.tmp / "final.bin", expected_size=5)

    def test_commit_fsyncs_with_writable_descriptor(self) -> None:
        # Regression: a read-only handle made ``os.fsync`` raise EBADF on Windows at 100%,
        # after every byte was already on disk.  Commit must succeed and land the final file.
        path = self.tmp / "part.bin"
        final = self.tmp / "nested" / "final.bin"
        part = PartFile(path, 8)
        writer = part.writer(0)
        writer.write(0, b"abcdefgh")
        result = part.commit(final, expected_size=8)
        self.assertTrue(result.exists())
        self.assertEqual(result.stat().st_size, 8)
        self.assertEqual(result.read_bytes(), b"abcdefgh")
        self.assertFalse(path.exists())

    def test_fsync_after_handles_closed(self) -> None:
        part = PartFile(self.tmp / "part.bin", 4)
        writer = part.writer(0)
        writer.write(0, b"data")
        writer.close()
        part.fsync()  # must not raise after the writers are gone
        self.assertTrue((self.tmp / "part.bin").exists())
        self.assertEqual((self.tmp / "part.bin").stat().st_size, 4)
        part.close()

    def test_fsync_missing_file_is_an_error(self) -> None:
        part = PartFile(self.tmp / "part.bin", 4)
        os.unlink(part.path)
        with self.assertRaises(PartFileError):
            part.fsync()
        part.close()

    def test_unknown_size_starts_empty(self) -> None:
        part = PartFile(self.tmp / "part.bin", None)
        self.assertEqual(part.path.stat().st_size, 0)
        part.close()


if __name__ == "__main__":
    unittest.main()
