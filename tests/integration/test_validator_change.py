"""A resource that changes mid-flight must restart, never publish a mixed-generation file."""

from __future__ import annotations

import unittest

from tests.support import (
    RecordingProgressStore,
    ServerTestCase,
    make_payload,
    run_engine,
    sha256_bytes,
    sha256_file,
)


class ValidatorChangeTests(ServerTestCase):
    def test_validator_change_mid_flight_restarts_with_the_new_payload(self) -> None:
        size = 2 * 1024 * 1024
        old_payload = make_payload(size, seed=0)
        new_payload = make_payload(size, seed=1)
        self.assertNotEqual(sha256_bytes(old_payload), sha256_bytes(new_payload))

        server = self.serve(size=size, seed=0, etag='"v1"')
        # The probe serves exactly one byte (Range: bytes=0-0).  The next request sees the
        # new body and validator, so its ``If-Range: "v1"`` is rejected with a full 200.
        server.schedule_mutation(after_bytes=1, payload=new_payload, etag='"v2"')
        dest = self.tmp / "changed.bin"
        store = RecordingProgressStore()

        result = run_engine(server.url("/file.bin"), dest, conns=1,
                            min_segment_bytes=1, progress_store=store)

        self.assertTrue(result.complete)
        self.assertGreaterEqual(result.restarts, 1)
        self.assertEqual(dest.read_bytes(), new_payload)
        self.assertEqual(sha256_file(dest), sha256_bytes(new_payload))
        self.assertTrue(any(entry.headers.get("If-Range") == '"v1"'
                            for entry in server.request_log),
                        "the engine must send If-Range on its ranged requests")
        self.assertGreaterEqual(server.status_counts.get(200, 0), 1)


if __name__ == "__main__":
    unittest.main()
