"""Compare classified fault results for two exact MCP Python SDK versions."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fault_lab.evidence import aggregate_runs, compare_aggregated
from scripts.classify_report import classify


def _rows(data: dict) -> list[dict]:
    if data.get("aggregated"):
        return data["aggregated"]
    return aggregate_runs(data["runs"], classify)


def _load(path: Path) -> tuple[dict, list[dict]]:
    data = json.loads(path.read_text())
    meta = data.get("meta") or {}
    return meta, _rows(data)


def render(report: dict) -> str:
    left, right = report["left"], report["right"]
    lines = [
        "# SDK regression comparison",
        "",
        f"- Left: MCP Python SDK {left['mcp']} at {left['ran_at']} ({left.get('profile')})",
        f"- Right: MCP Python SDK {right['mcp']} at {right['ran_at']} ({right.get('profile')})",
        "- Scope: MCP Python SDK only. Cross-SDK compatibility is not claimed.",
        "",
        f"Regressions: {len(report['regressions'])}. Improvements: {len(report['improvements'])}. "
        f"Unchanged: {len(report['unchanged'])}.",
        "",
    ]
    for title, rows in (("Regressions", report["regressions"]), ("Improvements", report["improvements"])):
        lines.append(f"## {title}")
        lines.append("")
        if not rows:
            lines.append("None.")
        for row in rows:
            lost = f" (no longer {', '.join(row['lost'])})" if row.get("lost") else ""
            gained = f" (now {', '.join(row['gained'])})" if row.get("gained") else ""
            lines.append(f"- {row['scenario']} mode={row['mode']}: {row['left']} -> {row['right']}{lost}{gained}")
        lines.append("")
    return "\n".join(lines)


def _collect(paths: list[str]) -> list[Path]:
    found: list[Path] = []
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            found.extend(sorted(path.rglob("classified.json")))
        else:
            found.append(path)
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", nargs="+", help="classified.json files or directories that contain them")
    parser.add_argument("--out", type=Path, default=Path("comparison.md"))
    args = parser.parse_args()
    loaded = [_load(path) for path in _collect(args.reports)]
    if len(loaded) < 2:
        raise SystemExit("need classified results for at least two SDK runs")
    baseline = next((item for item in loaded if item[0].get("profile") == "baseline"), loaded[0])
    sections = []
    failed = False
    for meta, rows in loaded:
        if meta is baseline[0] and rows is baseline[1]:
            continue
        report = compare_aggregated(baseline[0], baseline[1], meta, rows)
        sections.append(render(report))
        if report["regressions"]:
            failed = True
    text = "\n".join(sections)
    args.out.write_text(text)
    print(text)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
