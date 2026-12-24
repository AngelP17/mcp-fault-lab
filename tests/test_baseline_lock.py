import os
import unittest
from pathlib import Path
from unittest import mock

from fault_lab.baseline_lock import environment_mismatches, parse_direct_requirements, parse_lock, runtime_mismatches

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "requirements-baseline.lock"
DIRECT = ROOT / "requirements-baseline.txt"


class BaselineLockTests(unittest.TestCase):
    def test_lock_pins_every_resolved_distribution_with_hashes(self):
        text = LOCK.read_text()
        pinned = parse_lock(text)
        direct = parse_direct_requirements(DIRECT.read_text())
        self.assertIn("3.13", text)
        self.assertIn("x86_64-manylinux_2_28", text)
        self.assertGreater(len(pinned), len(direct))
        self.assertEqual(pinned["mcp"]["version"], "2.3.0")
        for name, spec in direct.items():
            self.assertIn(name, pinned, name)
            self.assertTrue(spec.contains(pinned[name]["version"]), f"{name} {pinned[name]['version']} outside {spec}")
        for name, item in pinned.items():
            self.assertRegex(item["version"], r"^\d")
            self.assertTrue(item["hashes"], name)
            self.assertTrue(all(h.startswith("sha256:") for h in item["hashes"]))

    def test_parser_rejects_ranges_and_missing_hashes(self):
        with self.assertRaises(ValueError):
            parse_lock("uvicorn>=0.30\n")
        with self.assertRaises(ValueError):
            parse_lock("uvicorn==0.55.0\n")

    def test_another_interpreter_or_machine_is_not_what_was_locked(self):
        def runtime(python="CPython", version=(3, 13), system="Linux", machine="x86_64", libc=("glibc", "2.39")):
            info = mock.Mock(major=version[0], minor=version[1])
            with (mock.patch("platform.python_implementation", return_value=python),
                  mock.patch("platform.libc_ver", return_value=libc), mock.patch("platform.system", return_value=system), mock.patch("platform.machine", return_value=machine),
                  mock.patch("fault_lab.baseline_lock.sys", mock.Mock(version_info=info))):
                return runtime_mismatches()

        self.assertEqual(runtime(), [])
        self.assertEqual(runtime(libc=("glibc", "2.28")), [])
        for change in ({"python": "PyPy"}, {"version": (3, 12)}, {"system": "Darwin"}, {"machine": "aarch64"},
                       {"libc": ("glibc", "2.27")}, {"libc": ("", "")}):
            with self.subTest(change=change):
                self.assertEqual(len(runtime(**change)), 1)

    @unittest.skipUnless(
        os.environ.get("FAULT_LAB_PROFILE", "baseline") == "baseline",
        "the installed environment is compared to the lock only for the baseline profile",
    )
    def test_installed_environment_matches_the_lock(self):
        mismatches = environment_mismatches(parse_lock(LOCK.read_text()))
        self.assertEqual(mismatches, [])
