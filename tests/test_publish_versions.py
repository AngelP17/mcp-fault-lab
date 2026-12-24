import contextlib
import io
import unittest
from pathlib import Path
from unittest import mock

from fault_lab.publish import render_versions
from fault_lab.run import matches_lock

META = {
    "mcp": "2.3.0",
    "otel": "1.45.3",
    "python": "3.13.18",
    "ran_at": "2026-12-04 15:10:00 UTC",
    "profile": "baseline",
    "reproducible": True,
    "cross_sdk": False,
    "sdk_scope": "MCP Python SDK only",
    "lockfile": "requirements-baseline.lock",
    "lock_sha256": "abc",
    "distributions": {"mcp": "2.3.0", "httpx2": "2.18.0"},
}


class PublishTests(unittest.TestCase):
    def test_dated_result_names_the_exact_sdk_and_refuses_cross_sdk_scope(self):
        text = render_versions(META, lock_sha256="abc")
        self.assertIn("MCP Python SDK: 2.3.0", text)
        self.assertIn("2026-12-04 15:10:00 UTC", text)
        self.assertIn("Reproducible: yes", text)
        self.assertIn("requirements-baseline.lock", text)
        self.assertIn("sha256:abc", text)
        self.assertIn("httpx2==2.18.0", text)
        self.assertIn("Cross-SDK compatibility: not claimed", text)
        self.assertIn("Real-model adversarial evaluation: out of scope", text)

    def test_hash_mismatch_is_rejected(self):
        with self.assertRaises(ValueError):
            render_versions(META, lock_sha256="def")

    def test_floating_profile_is_dated_but_not_called_reproducible(self):
        meta = {**META, "profile": "latest", "reproducible": False, "lockfile": None, "lock_sha256": None}
        text = render_versions(meta, lock_sha256=None)
        self.assertIn("MCP Python SDK: 2.3.0", text)
        self.assertIn("Reproducible: no", text)

    def test_only_an_environment_that_matches_the_lock_is_reproducible(self):
        lock = Path(__file__).resolve().parents[1] / "requirements-baseline.lock"
        for problems in ([], ["mcp installed 2.4.1 != lock 2.3.0"]):
            stderr = io.StringIO()
            with (self.subTest(problems=problems), contextlib.redirect_stderr(stderr),
                  mock.patch("fault_lab.run.runtime_mismatches", return_value=[]),
                  mock.patch("fault_lab.run.environment_mismatches", return_value=problems)):
                self.assertEqual(matches_lock(lock), not problems)
                self.assertEqual("mcp installed 2.4.1" in stderr.getvalue(), bool(problems))
        self.assertFalse(matches_lock(lock.with_name("no-such.lock")))
