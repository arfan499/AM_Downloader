"""Cross-host redirects must not forward the user's Authorization or Cookie."""

from __future__ import annotations

import unittest

from tests.support import ServerTestCase, run_engine, sha256_bytes, sha256_file


def _sensitive(entry: object) -> bool:
    headers = getattr(entry, "headers")
    return any(key.lower() in ("authorization", "cookie") for key in headers)


class CrossHostCredentialTests(ServerTestCase):
    def test_redirect_target_never_sees_origin_credentials(self) -> None:
        target = self.serve(size=256 * 1024, seed=13)
        origin = self.serve(size=1024, redirect_to=target.url("/file.bin"))
        dest = self.tmp / "out.bin"

        result = run_engine(
            origin.url("/file.bin"), dest, conns=2, min_segment_bytes=1,
            auth=("user", "pass"), headers={"Cookie": "session=secretvalue"})

        self.assertTrue(result.complete)
        self.assertEqual(sha256_file(dest), sha256_bytes(target.payload))

        # The origin did receive the credentials the caller supplied ...
        self.assertTrue(any(_sensitive(entry) for entry in origin.request_log))
        # ... but no request to the redirect target carried them.
        leaked = [entry for entry in target.request_log if _sensitive(entry)]
        self.assertEqual(leaked, [])


if __name__ == "__main__":
    unittest.main()
