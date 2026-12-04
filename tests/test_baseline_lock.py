import os
import unittest
from pathlib import Path

from fault_lab.baseline_lock import environment_mismatches, parse_direct_requirements, parse_lock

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

    @unittest.skipUnless(
        os.environ.get("FAULT_LAB_PROFILE", "baseline") == "baseline",
        "the installed environment is compared to the lock only for the baseline profile",
    )
    def test_installed_environment_matches_the_lock(self):
        mismatches = environment_mismatches(parse_lock(LOCK.read_text()))
        self.assertEqual(mismatches, [])
