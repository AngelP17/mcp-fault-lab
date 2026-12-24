"""Classify complete lab output without hiding unknown failures."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fault_lab.evidence import aggregate_runs, execution_error

# (scenario, mode or None for any, check) -> upstream issue. lost_reply reaches the same defect only in auto
# mode, where the server answers with application/json; in legacy mode it answers with SSE.
ISSUE_3522 = "https://github.com/modelcontextprotocol/python-sdk/issues/3522"
KNOWN = {
    ("truncate_json", None, "transport_error_kills_client"): ISSUE_3522,
    ("lost_reply", "auto", "transport_error_kills_client"): ISSUE_3522,
}
# auto + legacy for every network scenario and every lifecycle probe.
DEFAULT_EXPECTED_RUNS = 48


def known_failures(run):
    return {check: url for (scenario, mode, check), url in KNOWN.items()
            if scenario == run["scenario"] and mode in (None, run.get("mode"))}


def classify(run):
    failures = {c["check"] for c in run["checks"] if c["level"] == "FAIL"}
    if "fault_not_applied" in failures or not run.get("outcome"):
        return "ERROR"
    expected = set(known_failures(run))
    if failures - expected:
        return "FAIL"
    if failures:
        return "XFAIL"
    if expected:
        return "XPASS"
    return "PASS"


def main():
    p = argparse.ArgumentParser()
    p.add_argument("report", type=Path)
    p.add_argument("--runner-exit", type=int, required=True)
    p.add_argument("--expected-runs", type=int, default=DEFAULT_EXPECTED_RUNS)
    p.add_argument("--repeats", type=int, default=1)
    a = p.parse_args()
    data = json.loads(a.report.read_text())
    runs = data["runs"]
    repeats = data.get("meta", {}).get("repeats", a.repeats)
    if repeats != a.repeats:
        raise SystemExit("ERROR: report repeat count does not match --repeats")
    problem = execution_error(runs, a.runner_exit, a.expected_runs, a.repeats)
    if problem:
        raise SystemExit(f"ERROR: incomplete or invalid harness execution: {problem}")
    rows = aggregate_runs(runs, classify)
    data["aggregated"] = rows
    data["classified_runs"] = [
        {"scenario": r["scenario"], "mode": r["mode"], "verdict": r["verdict"], "flake_rate": r["flake_rate"], "repeats": r["repeats"]}
        for r in rows
    ]
    a.report.with_name("classified.json").write_text(json.dumps(data, indent=2) + "\n")
    meta = data["meta"]
    lines = ["# Regression matrix", "",
             f"SDK: {meta['mcp']} | Date: {meta.get('ran_at')} | Repeats: {a.repeats} | Commit: {meta.get('commit')}",
             "",
             "| Scenario | Mode | Expected | Outcomes | Flake rate | Verdict | Issue |",
             "|---|---|---|---|---|---|---|"]
    for r in rows:
        issue = next(iter(known_failures(r).values()), "")
        lines.append(
            f"| {r['scenario']} | {r['mode']} | {r['expect']} | {r['outcomes']} | {r['flake_rate']:.3f} | {r['verdict']} | {issue} |"
        )
    a.report.with_name("matrix.md").write_text("\n".join(lines) + "\n")
    return int(any(r["verdict"] in {"FAIL", "ERROR", "FLAKY"} for r in rows))


if __name__ == "__main__":
    raise SystemExit(main())
