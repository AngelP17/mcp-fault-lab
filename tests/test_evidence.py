import unittest

from fault_lab.evidence import aggregate_runs, compare_aggregated, execution_error, flake_rate
from fault_lab.scenarios import LIFECYCLE, SCENARIOS
from scripts.classify_report import DEFAULT_EXPECTED_RUNS, classify
from scripts.compare_reports import render


def _run(scenario, outcome, checks, mode="auto", **session):
    return {
        "scenario": scenario,
        **session,
        "mode": mode,
        "outcome": outcome,
        "checks": [{"check": name, "level": level} for level, name in checks],
    }


class FlakeTests(unittest.TestCase):
    def test_stable_run_has_zero_flake_rate(self):
        self.assertEqual(flake_rate(["error", "error", "error"]), 0.0)

    def test_minority_outcome_is_the_flake_rate(self):
        self.assertEqual(flake_rate(["error", "error", "hang"]), 1 / 3)

    def test_stable_known_failure_stays_xfail(self):
        runs = [
            _run("truncate_json", "client_crashed", [("FAIL", "transport_error_kills_client")]),
            _run("truncate_json", "client_crashed", [("FAIL", "transport_error_kills_client")]),
        ]
        row = aggregate_runs(runs, classify)[0]
        self.assertEqual(row["verdict"], "XFAIL")
        self.assertEqual(row["flake_rate"], 0.0)
        self.assertEqual(row["repeats"], 2)

    def test_disagreement_is_flaky_instead_of_a_passing_majority(self):
        runs = [
            _run("http_500", "error", []),
            _run("http_500", "error", []),
            _run("http_500", "hang", [("FAIL", "unexpected_outcome")]),
        ]
        row = aggregate_runs(runs, classify)[0]
        self.assertEqual(row["verdict"], "FLAKY")
        self.assertAlmostEqual(row["flake_rate"], 1 / 3)

    def test_execution_requires_every_identity_to_repeat(self):
        runs = [_run("baseline_ok", "ok", []), _run("baseline_ok", "ok", [], mode="legacy")]
        self.assertIsNone(execution_error(runs, 0, expected_identities=2, repeats=1))
        self.assertIsNotNone(execution_error(runs, 0, expected_identities=2, repeats=3))
        self.assertIsNotNone(execution_error(runs, 2, expected_identities=2, repeats=1))

    def test_full_catalog_matches_classifier_expectation(self):
        self.assertEqual(DEFAULT_EXPECTED_RUNS, (len(SCENARIOS) + len(LIFECYCLE)) * 2)
        self.assertEqual({sc.id for sc in LIFECYCLE}, {"cancel_inflight", "cancel_stalled_session", "reopen_session"})


class CompareTests(unittest.TestCase):
    def _meta(self, version, when):
        return {"mcp": version, "ran_at": when, "profile": version}

    def test_refuses_reports_without_an_exact_dated_sdk_version(self):
        with self.assertRaises(ValueError):
            compare_aggregated({"mcp": "", "ran_at": "2026-12-04"}, [], {"mcp": "2.3.0", "ran_at": "2026-12-04"}, [])

    def test_new_failure_is_a_regression_and_a_fixed_known_failure_is_an_improvement(self):
        left = [
            {"scenario": "http_500", "mode": "auto", "verdict": "PASS", "flake_rate": 0.0},
            {"scenario": "truncate_json", "mode": "auto", "verdict": "XFAIL", "flake_rate": 0.0},
        ]
        right = [
            {"scenario": "http_500", "mode": "auto", "verdict": "FAIL", "flake_rate": 0.0},
            {"scenario": "truncate_json", "mode": "auto", "verdict": "XPASS", "flake_rate": 0.0},
        ]
        report = compare_aggregated(self._meta("2.3.0", "2026-10-20"), left, self._meta("2.4.0", "2026-12-04"), right)
        self.assertEqual(report["left"]["mcp"], "2.3.0")
        self.assertEqual(report["right"]["mcp"], "2.4.0")
        self.assertEqual(report["regressions"], [{"scenario": "http_500", "mode": "auto", "left": "PASS", "right": "FAIL"}])
        self.assertEqual(report["improvements"], [{"scenario": "truncate_json", "mode": "auto", "left": "XFAIL", "right": "XPASS"}])

    def test_a_new_flake_is_a_regression(self):
        left = [{"scenario": "stall_with_timeout", "mode": "legacy", "verdict": "PASS", "flake_rate": 0.0}]
        right = [{"scenario": "stall_with_timeout", "mode": "legacy", "verdict": "FLAKY", "flake_rate": 0.5}]
        report = compare_aggregated(self._meta("2.3.0", "2026-12-04"), left, self._meta("2.3.1", "2026-12-04"), right)
        self.assertEqual(len(report["regressions"]), 1)
        self.assertEqual(report["unchanged"], [])

    def _pair(self, after, before={"recovered": True, "teardown_clean": True}):
        rows = [aggregate_runs([_run("http_503", "error", [], **state)] * 3, classify) for state in (before, after)]
        return compare_aggregated(self._meta("2.3.0", "2026-12-04"), rows[0], self._meta("2.4.1", "2026-12-24"), rows[1])

    def test_a_session_that_stops_recovering_is_a_regression_although_the_verdict_stays_pass(self):
        for key in ("recovered", "teardown_clean"):
            with self.subTest(key=key):
                report = self._pair({"recovered": True, "teardown_clean": True, key: False})
                self.assertEqual(report["regressions"], [
                    {"scenario": "http_503", "mode": "auto", "left": "PASS", "right": "PASS", "lost": [key]}])
                self.assertIn(f"no longer {key}", render(report))

    def test_a_session_that_starts_recovering_is_an_improvement(self):
        lost = {"recovered": False, "teardown_clean": True}
        report = self._pair({"recovered": True, "teardown_clean": True}, before=lost)
        self.assertEqual((len(report["improvements"]), report["regressions"]), (1, []))
        self.assertIn("PASS -> PASS (now recovered)", render(report))
        self.assertEqual(self._pair(lost, before=lost)["regressions"], [])

    def test_recovery_that_comes_and_goes_is_a_flake(self):
        runs = [_run("http_503", "error", [], recovered=r, teardown_clean=True) for r in (True, True, False)]
        self.assertEqual(aggregate_runs(runs, classify)[0]["verdict"], "FLAKY")
