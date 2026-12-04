"""Planner integration: probes, range confirmation, redirects and hostile filenames."""

from __future__ import annotations

import unittest

from amdownloader.engine.errors import AuthError
from amdownloader.engine.planner import probe
from amdownloader.fs.naming import safe_target
from tests.support import ServerTestCase


class PlannerTests(ServerTestCase):
    def test_head_and_ranged_probe_agree(self) -> None:
        server = self.serve(size=2048, etag='"v1"')
        plan = probe(server.url("/file.bin"))
        self.assertEqual(plan.size, 2048)
        self.assertTrue(plan.ranges_ok)
        self.assertEqual(plan.etag, '"v1"')
        self.assertEqual(plan.final_url, server.url("/file.bin"))
        self.assertTrue(plan.credentials_allowed)

    def test_server_without_range_support(self) -> None:
        server = self.serve(size=2048, no_ranges=True)
        plan = probe(server.url("/file.bin"))
        self.assertFalse(plan.ranges_ok)
        self.assertEqual(plan.size, 2048)

    def test_server_that_lies_about_range_support(self) -> None:
        # Advertises ``Accept-Ranges: bytes`` but answers a ranged GET with 200.
        server = self.serve(size=2048, ignore_range=True)
        plan = probe(server.url("/file.bin"))
        self.assertFalse(plan.ranges_ok)

    def test_empty_resource_probes_as_size_zero(self) -> None:
        server = self.serve(size=0)
        plan = probe(server.url("/file.bin"))
        self.assertEqual(plan.size, 0)
        self.assertFalse(plan.ranges_ok)

    def test_redirects_are_followed(self) -> None:
        server = self.serve(size=1024, redirects=2)
        plan = probe(server.url("/file.bin"))
        self.assertEqual(plan.size, 1024)
        self.assertTrue(plan.final_url.endswith("/file.bin"))
        # HEAD and the ranged GET each traverse two 302 hops.
        self.assertEqual(server.status_counts.get(302), 4)

    def test_auth_is_required_and_accepted(self) -> None:
        server = self.serve(size=1024, auth=("user", "pass"))
        with self.assertRaises(AuthError):
            probe(server.url("/file.bin"))
        plan = probe(server.url("/file.bin"), auth=("user", "pass"))
        self.assertEqual(plan.size, 1024)
        self.assertTrue(any(entry.headers.get("Authorization")
                            for entry in server.request_log))

    def test_hostile_content_disposition_stays_inside_target(self) -> None:
        server = self.serve(
            size=1024,
            content_disposition='attachment; filename="../../../Windows/System32/evil.dll"')
        plan = probe(server.url("/file.bin"))
        self.assertEqual(plan.filename, "evil.dll")
        base = self.tmp.resolve()
        self.assertEqual(safe_target(base, plan.filename).parent, base)

    def test_cross_host_redirect_disallows_credentials(self) -> None:
        target = self.serve(size=1024, seed=5)
        origin = self.serve(size=1024, redirect_to=target.url("/file.bin"))
        plan = probe(origin.url("/file.bin"), headers={"Cookie": "session=secret"})
        self.assertEqual(plan.final_url, target.url("/file.bin"))
        self.assertFalse(plan.credentials_allowed)
        sensitive = [entry for entry in target.request_log
                     if any(key.lower() in ("authorization", "cookie")
                            for key in entry.headers)]
        self.assertEqual(sensitive, [])


if __name__ == "__main__":
    unittest.main()
