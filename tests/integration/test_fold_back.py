"""Fold-back must keep coverage exact and never leave a hole of unfetched zeros."""

from __future__ import annotations

import unittest
from pathlib import Path

from amdownloader.engine.segmenter import (
    coverage,
    fold_back,
    initial_tasks,
    verify_written,
)
from amdownloader.fs.partfile import PartFile
from tests.support import (
    ServerTestCase,
    TemporaryDirTestCase,
    make_payload,
    run_engine,
    sha256_bytes,
    sha256_file,
)


class FoldBackArithmeticTests(TemporaryDirTestCase):
    def test_claimed_neighbour_is_never_extended(self) -> None:
        # The hole bug: growing an in-flight range makes ``complete()`` advance ``pos`` past
        # bytes the worker's response never carried.
        tasks = initial_tasks(4096, 2)
        owner, split = tasks
        owner.claimed_by = "0"
        owner.pos = 1024
        with self.assertRaises(ValueError):
            fold_back(tasks, split)
        self.assertEqual(coverage(tasks), [(0, 4095)])
        self.assertEqual(owner.end, 2047)

    def test_unclaimed_fold_is_byte_exact(self) -> None:
        payload = make_payload(4096, seed=3)
        tasks = initial_tasks(4096, 2)
        owner, split = tasks
        owner.pos = 2048
        split.pos = 2048

        fold_back(tasks, split)
        self.assertEqual(coverage(tasks), [(0, 4095)])

        part = PartFile(self.tmp / "part.bin", 4096)
        writer = part.writer(0)
        writer.write(0, payload[:2048])
        writer.write(2048, payload[2048:])
        writer.close()
        owner.pos = 4096
        owner.done = True
        part.close()

        self.assertEqual(part.path.read_bytes(), payload)
        self.assertTrue(verify_written(tasks, 4096))


class FoldBackEngineTests(ServerTestCase):
    def test_engine_with_aggressive_folding_is_byte_exact(self) -> None:
        size = 1024 * 1024
        server = self.serve(size=size, seed=9)
        dest = self.tmp / "out.bin"

        result = run_engine(server.url("/file.bin"), dest, conns=4,
                            min_segment_bytes=1, fold_after=0.0)

        self.assertTrue(result.complete)
        self.assertEqual(sha256_file(dest), sha256_bytes(server.payload))
        self.assertEqual(Path(dest).stat().st_size, size)
        self.assertFalse(Path(str(dest) + ".amdl-part").exists())


if __name__ == "__main__":
    unittest.main()
