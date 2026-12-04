"""Kill the CLI mid-download, then resume: the file must be byte-exact and not refetched."""

from __future__ import annotations

import time
import unittest
from pathlib import Path

from tests.support import ServerTestCase, sha256_bytes, sha256_file, start_cli

SIZE = 8 * 1024 * 1024


class ResumeTests(ServerTestCase):
    def test_resume_after_kill_is_byte_exact_and_partial(self) -> None:
        server = self.serve(size=SIZE, seed=11, per_conn_bps=512 * 1024,
                            chunk_bytes=64 * 1024)
        dest = self.tmp / "out.bin"
        db = self.tmp / "state.db"
        part = Path(str(dest) + ".amdl-part")

        proc = start_cli(server.url("/file.bin"), dest, db, conns=4)
        try:
            self.assertTrue(server.wait_for_bytes(4 * 1024 * 1024, timeout=30))
            # The engine checkpoints about once per second; let at least one land.
            time.sleep(0.8)
            proc.kill()
            proc.wait(timeout=10)
        finally:
            if proc.poll() is None:  # pragma: no cover - defensive
                proc.kill()
                proc.wait(timeout=10)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

        self.assertFalse(dest.exists())
        self.assertTrue(part.exists())
        self.assertEqual(part.stat().st_size, SIZE)

        served_before = server.bytes_served
        self.assertLess(served_before, SIZE)

        resume = start_cli(server.url("/file.bin"), dest, db, "--resume", conns=4)
        stdout, stderr = resume.communicate(timeout=120)

        self.assertEqual(resume.returncode, 0, stderr)
        expected = sha256_bytes(server.payload)
        self.assertIn(expected, stdout)
        self.assertEqual(sha256_file(dest), expected)
        self.assertFalse(part.exists())

        refetched = server.bytes_served - served_before
        self.assertLess(refetched, SIZE,
                        f"resume refetched {refetched} of {SIZE} bytes")


if __name__ == "__main__":
    unittest.main()
