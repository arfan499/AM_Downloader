"""V6 regression: ``tools/verify_release.py`` must be able to fail.

The script used to print ``CHECK`` for a broken asset download URL and still exit 0, so the
release routine could never notice.  It must exit non-zero when any asset row is not ``OK``,
and also when the published latest tag does not match the version in
``src/amdownloader/__init__.py``.  The printed lines keep their exact former format, because
the release routine reads them.

No network here: ``probe`` and the release payload are injected, and ``local_version`` only
reads a file in this repository.
"""

from __future__ import annotations

import contextlib
import io
import unittest

import amdownloader
from tools import verify_release

GOOD_REDIRECT = "https://objects.githubusercontent.com/asset?signature=secret-token"


def _release(tag: str = "v0.6.4") -> dict[str, object]:
    return {
        "tag_name": tag,
        "published_at": "2026-12-14T00:00:00Z",
        "assets": [{"name": name} for name in verify_release.ASSETS],
    }


def _all_ok(url: str) -> tuple[int, str]:
    return (302, GOOD_REDIRECT)


def _run(latest: dict[str, object], probe, version: str) -> str:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = verify_release.check(latest, probe_fn=probe, version=version)
    return f"{code}\n{buffer.getvalue()}"


class VerifyReleaseGateTests(unittest.TestCase):
    def test_five_ok_rows_and_a_matching_tag_exit_zero(self) -> None:
        report = _run(_release(), _all_ok, "0.6.4")
        code, _, body = report.partition("\n")
        self.assertEqual(code, "0", body)
        self.assertEqual(body.count("OK"), len(verify_release.ASSETS))
        self.assertNotIn("CHECK", body)

    def test_one_check_row_exits_non_zero(self) -> None:
        seen: list[str] = []

        def probe(url: str) -> tuple[int, str]:
            seen.append(url.rsplit("/", 1)[-1])
            if len(seen) == len(verify_release.ASSETS):
                return (404, "")  # the asset is missing from the release
            return _all_ok(url)

        report = _run(_release(), probe, "0.6.4")
        code, _, body = report.partition("\n")
        self.assertEqual(code, "1", f"a CHECK row must not exit 0:\n{body}")
        self.assertIn("CHECK", body)
        self.assertEqual(len(seen), len(verify_release.ASSETS),
                         "every asset must still be probed, even after a failure")

    def test_a_redirected_error_without_a_location_exits_non_zero(self) -> None:
        # A 302 with no Location header is not a resolvable asset URL.
        report = _run(_release(), lambda url: (302, ""), "0.6.4")
        self.assertEqual(report.partition("\n")[0], "1")

    def test_a_tag_that_is_not_the_local_version_exits_non_zero(self) -> None:
        report = _run(_release(tag="v0.6.3"), _all_ok, "0.6.4")
        code, _, body = report.partition("\n")
        self.assertEqual(code, "1", f"a stale tag line must not pass the gate:\n{body}")
        self.assertIn("v0.6.3", body)

    def test_a_tag_without_the_v_prefix_still_matches(self) -> None:
        report = _run(_release(tag="0.6.4"), _all_ok, "0.6.4")
        self.assertEqual(report.partition("\n")[0], "0")

    def test_the_printed_report_keeps_the_existing_format(self) -> None:
        report = _run(_release(), _all_ok, "0.6.4")
        _, _, body = report.partition("\n")
        lines = body.splitlines()
        self.assertEqual(lines[0], "latest tag : v0.6.4")
        self.assertEqual(lines[1], "published  : 2026-12-14T00:00:00Z")
        self.assertEqual(lines[2], "assets     : " + ", ".join(verify_release.ASSETS))
        self.assertEqual(lines[3], "")
        self.assertEqual(len(lines[4:4 + len(verify_release.ASSETS)]), len(verify_release.ASSETS))
        for line in lines[4:4 + len(verify_release.ASSETS)]:
            self.assertTrue(line.startswith("OK    "), line)
            # The signature query string must never reach the report.
            self.assertNotIn("secret-token", line)

    def test_local_version_matches_the_package(self) -> None:
        self.assertEqual(verify_release.local_version(), amdownloader.__version__)

    def test_importing_the_tool_opens_no_network(self) -> None:
        # Reaching this test at all proves the module body no longer fires requests; assert
        # the entry point is a function so ``main`` is only run deliberately.
        self.assertTrue(callable(verify_release.main))
        self.assertTrue(callable(verify_release.check))


if __name__ == "__main__":
    unittest.main()
