"""A server that lies about ranges, lengths or encoding must never corrupt the file.

Each scenario calls ``ConnectionWorker._transfer`` exactly once: a lying server leaves a
partial or unconsumed body on the socket, and reusing that keep-alive connection would turn
a validation failure into an unrelated transient error.
"""

from __future__ import annotations

import unittest

from amdownloader.engine.errors import PermanentError, ResponseMismatch, TransientError
from amdownloader.engine.planner import probe
from amdownloader.engine.scheduler import SegmentScheduler
from amdownloader.engine.segmenter import SegmentTask
from amdownloader.engine.worker import ConnectionWorker
from amdownloader.fs.partfile import PartFile
from tests.support import ServerTestCase, run_engine

SIZE = 4096


class LyingServerTransferTests(ServerTestCase):
    def _transfer_once(self, **config: object):
        server = self.serve(size=SIZE, **config)
        plan = probe(server.url("/file.bin"))
        part = PartFile(self.tmp / "part.bin", plan.size)
        self.addCleanup(part.close)
        writer = part.writer(0)
        self.addCleanup(writer.close)
        task = SegmentTask(idx=0, start=0, end=int(plan.size) - 1)
        scheduler = SegmentScheduler([task], max_workers=1, size=plan.size,
                                     min_segment_bytes=1)
        worker = ConnectionWorker(0, plan.final_url, scheduler, part, plan, timeout=5.0)
        self.addCleanup(worker.connection.close)
        return worker, task, writer

    def test_content_range_offset_is_rejected(self) -> None:
        worker, task, writer = self._transfer_once(lie_offset=500)
        with self.assertRaises(ResponseMismatch) as caught:
            worker._transfer(task, writer)
        self.assertIn("server sent bytes", str(caught.exception))

    def test_truncated_body_is_a_transient_error(self) -> None:
        worker, task, writer = self._transfer_once(truncate_ratio=0.5)
        with self.assertRaises(TransientError) as caught:
            worker._transfer(task, writer)
        self.assertNotIsInstance(caught.exception, ResponseMismatch)

    def test_content_encoding_on_a_ranged_response_is_rejected(self) -> None:
        worker, task, writer = self._transfer_once(lie_encoding="gzip")
        with self.assertRaises(ResponseMismatch) as caught:
            worker._transfer(task, writer)
        self.assertIn("Content-Encoding", str(caught.exception))

    def test_engine_gives_up_on_a_lying_offset(self) -> None:
        server = self.serve(size=SIZE, lie_offset=500)
        dest = self.tmp / "out.bin"
        with self.assertRaises(PermanentError):
            run_engine(server.url("/file.bin"), dest, conns=1, min_segment_bytes=1)
        self.assertFalse(dest.exists())


if __name__ == "__main__":
    unittest.main()
