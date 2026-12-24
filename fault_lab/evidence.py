"""Repeat aggregation and comparison of exact MCP Python SDK versions."""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any, Callable

SEVERITY = {"PASS": 0, "XPASS": 0, "XFAIL": 1, "FLAKY": 2, "FAIL": 3, "ERROR": 4}


# What happened to the session around the faulted call. The checks report a loss as WARN, so the
# verdict alone does not carry it.
SESSION_KEYS = ("recovered", "teardown_clean")


def flake_rate(values: list[Any]) -> float:
    if not values:
        raise ValueError("flake rate needs at least one observation")
    top = max(Counter(values).values())
    return (len(values) - top) / len(values)


def signature(run: dict[str, Any]) -> tuple[Any, ...]:
    checks = tuple(sorted(
        (c["level"], c["check"])
        for c in run.get("checks") or []
        if c["level"] == "FAIL"
    ))
    return (run.get("outcome"), checks, *(run.get(key) for key in SESSION_KEYS))


def aggregate_runs(runs: list[dict[str, Any]], classify: Callable[[dict[str, Any]], str]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for run in runs:
        groups[(run["scenario"], run["mode"])].append(run)
    rows = []
    for (scenario, mode), group in sorted(groups.items()):
        rate = flake_rate([signature(run) for run in group])
        verdicts = [classify(run) for run in group]
        rows.append({
            "scenario": scenario,
            "mode": mode,
            "expect": group[0].get("expect"),
            "repeats": len(group),
            "flake_rate": rate,
            "verdict": "FLAKY" if rate else verdicts[0],
            "outcomes": dict(Counter(run.get("outcome") for run in group)),
            **{key: all(bool(run.get(key)) for run in group) for key in SESSION_KEYS},
        })
    return rows


def execution_error(runs: list[dict[str, Any]], runner_exit: int, expected_identities: int, repeats: int) -> str | None:
    if runner_exit not in (0, 1):
        return "runner exit must be 0 or 1"
    if repeats < 1:
        return "repeats must be >= 1"
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for run in runs:
        groups[(run["scenario"], run["mode"])].append(run)
    if len(groups) != expected_identities:
        return f"expected {expected_identities} scenario/mode pairs, saw {len(groups)}"
    short = [f"{scenario}/{mode}={len(group)}" for (scenario, mode), group in sorted(groups.items()) if len(group) != repeats]
    if short:
        return f"expected {repeats} repeats for every scenario/mode, got {short[:5]}"
    return None


def compare_aggregated(
    left_meta: dict[str, Any],
    left_rows: list[dict[str, Any]],
    right_meta: dict[str, Any],
    right_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    for label, meta in (("left", left_meta), ("right", right_meta)):
        if not meta.get("mcp") or not meta.get("ran_at"):
            raise ValueError(f"{label} report needs an exact MCP SDK version and ran_at date")
    left_index = {(row["scenario"], row["mode"]): row for row in left_rows}
    right_index = {(row["scenario"], row["mode"]): row for row in right_rows}
    regressions = []
    improvements = []
    unchanged = []
    for key in sorted(set(left_index) | set(right_index)):
        left = left_index.get(key)
        right = right_index.get(key)
        scenario, mode = key
        item = {
            "scenario": scenario,
            "mode": mode,
            "left": None if left is None else left["verdict"],
            "right": None if right is None else right["verdict"],
        }
        if left is None or right is None:
            regressions.append(item)
            continue
        lost = [key for key in SESSION_KEYS if left.get(key) and right.get(key) is False]
        gained = [key for key in SESSION_KEYS if left.get(key) is False and right.get(key)]
        if lost:
            item["lost"] = lost
        if gained:
            item["gained"] = gained
        left_severity = SEVERITY[left["verdict"]]
        right_severity = SEVERITY[right["verdict"]]
        flake_grew = left["verdict"] == right["verdict"] == "FLAKY" and right["flake_rate"] > left["flake_rate"]
        if right_severity > left_severity or flake_grew or lost:
            regressions.append(item)
        elif right_severity < left_severity or gained:
            improvements.append(item)
        else:
            unchanged.append(item)
    return {
        "left": {"mcp": left_meta["mcp"], "ran_at": left_meta["ran_at"], "profile": left_meta.get("profile")},
        "right": {"mcp": right_meta["mcp"], "ran_at": right_meta["ran_at"], "profile": right_meta.get("profile")},
        "regressions": regressions,
        "improvements": improvements,
        "unchanged": unchanged,
        "cross_sdk": False,
    }
